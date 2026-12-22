"""Cell execution proof for the conformance CI cell matrix (ARCH-05).

One base end-to-end cell and one single-seam-swap cell per closed port must run
the identical pipeline definition unchanged and produce an identical governance
envelope. This module owns the committed reference pipeline definition
(``pipeline_definition.yaml``), the deterministic cell executor, and the
execution proof that pairs every single-seam-swap cell execution with the base
cell execution.

The pipeline definition is binding-agnostic: nodes name only a closed port and a
capability from that port's closed contract vocabulary, never an adapter,
binding or configuration. Each cell selects a reference or alternate
contract-reference binding per port from its matrix assignment. The base cell
selects the reference binding for every port; a single-seam-swap cell selects
the alternate binding for exactly one port. The alternate binding is a
reference-derived contract-reference fixture: it clones the reference manifest
payload with a distinct adapter identity, digest and conformance-kit proof
reference, and its adapter carries a distinct captured-wire fixture while
reusing the reference capability set, governance events, provenance table, fault
battery and edge battery. It is validated by the versioned conformance kit
before use. Each pipeline node is resolved through its selected binding's
capability probe and binding decision, and the cell's canonical governance
envelope preserves every used port's canonical envelope exactly, keyed by port
and without sorting, deduplicating or merging any field. The execution proof
diffs the base cell's canonical envelope against each single-seam-swap cell's
canonical envelope field by field and requires that diff to be empty; it also
records the envelope digest. Contract-reference bindings are conformance
fixtures and do not invoke a live adapter; the proof does not claim an
independently implemented alternate adapter.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any, Final

import yaml
from pydantic import BaseModel, ConfigDict, ValidationError

from farna.ci_cell_matrix import ALTERNATE_LEVEL, REFERENCE_LEVEL, CellMatrix, MatrixCell
from farna.core.capability_manifest import (
    CapabilityManifest,
    Port,
    load_capability_manifest,
    port_contract,
    run_capability_probe,
)
from farna.core.conformance_kit import (
    AdapterUnderTest,
    GovernanceEnvelope,
    WireFixture,
    WireReplayResult,
    build_governance_envelope,
    canonical_diff,
    contract_reference_adapter,
    proof_reference_from_kit_result,
    run_conformance_kit,
)
from farna.core.controller import decide_binding
from farna.port_contracts import reference_manifest_payload
from farna.ports import CapabilityProbeResult as PortCapabilityProbeResult

PIPELINE_DEFINITION_FILE: Final[str] = "pipeline_definition.yaml"
PIPELINE_SCHEMA_VERSION: Final[int] = 1
ALTERNATE_BINDING_PREFIX: Final[str] = "alternate-contract-reference"
CELL_GOVERNANCE_ENVELOPE_SCHEMA: Final[str] = "farna.cell-governance-envelope/1.0"


class PipelineDefinitionError(ValueError):
    """The committed reference pipeline definition is invalid."""


class CellExecutionError(RuntimeError):
    """A cell execution failed or its binding could not be selected."""


class PipelineStep(BaseModel):
    """One binding-agnostic pipeline step naming a closed port capability."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    port: str
    capability: str


class PipelineStepEdge(BaseModel):
    """One directed edge between two pipeline steps."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    source: str
    target: str


class PipelineDefinitionDocument(BaseModel):
    """The validated document shape of the committed reference pipeline definition."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: int
    id: str
    description: str
    nodes: tuple[PipelineStep, ...]
    edges: tuple[PipelineStepEdge, ...]


@dataclass(frozen=True, slots=True)
class PipelineDefinition:
    """One validated, binding-agnostic pipeline definition and its canonical digest."""

    id: str
    description: str
    nodes: tuple[PipelineStep, ...]
    edges: tuple[PipelineStepEdge, ...]
    digest: str


@dataclass(frozen=True, slots=True)
class CellBinding:
    """The binding selected for one port at one cell level."""

    port: str
    level: str
    adapter_identifier: str
    adapter_version: str
    adapter_digest: str
    manifest: CapabilityManifest
    exercised_capabilities: tuple[str, ...]
    governance_envelope: GovernanceEnvelope


@dataclass(frozen=True, slots=True)
class PortGovernanceEnvelope:
    """The canonical governance envelope of one port's selected binding in a cell."""

    port: str
    envelope: GovernanceEnvelope


@dataclass(frozen=True, slots=True)
class CellGovernanceEnvelope:
    """Canonical governance envelope for a cell, keyed by every used port.

    Composition is exact: each used port keeps its own canonical envelope in the
    caller-supplied closed-port order and no field is sorted, deduplicated,
    merged or omitted. A difference in any field of any used port's envelope is
    therefore a real difference the canonical diff records. The only
    normalization in the system happens when a per-port envelope is built from
    governance event names (see ``build_governance_envelope``).
    """

    schema: str
    ports: tuple[PortGovernanceEnvelope, ...]

    def to_canonical(self) -> dict[str, Any]:
        """Return the canonical JSON-compatible cell envelope shape used for diffing."""
        return {
            "schema": self.schema,
            "ports": [{"port": entry.port, "envelope": entry.envelope.to_canonical()} for entry in self.ports],
        }


@dataclass(frozen=True, slots=True)
class CellNodeOutcome:
    """Observed outcome of executing one pipeline node through its selected binding."""

    node_id: str
    port: str
    capability: str
    binding_identifier: str


@dataclass(frozen=True, slots=True)
class CellExecutionRecord:
    """Recorded execution of the identical pipeline definition in one cell."""

    cell_id: str
    cell_class: str
    swapped_port: str | None
    assignment: tuple[tuple[str, str], ...]
    pipeline_definition_id: str
    pipeline_definition_digest: str
    governance_envelope: CellGovernanceEnvelope
    governance_envelope_digest: str
    bindings: tuple[tuple[str, str], ...]
    node_outcomes: tuple[CellNodeOutcome, ...]


def _require_text(value: str, message: str) -> None:
    if not value.strip():
        raise PipelineDefinitionError(message)


def _validate_nodes(nodes: Sequence[PipelineStep]) -> dict[str, PipelineStep]:
    if not nodes:
        raise PipelineDefinitionError("pipeline definition must declare at least one node")
    by_id: dict[str, PipelineStep] = {}
    covered_ports: set[str] = set()
    for node in nodes:
        _require_text(node.id, "pipeline node id must not be blank")
        if node.id in by_id:
            raise PipelineDefinitionError(f"pipeline node ids must be unique; duplicate {node.id!r}")
        by_id[node.id] = node
        try:
            port = Port(node.port)
        except ValueError as exc:
            raise PipelineDefinitionError(f"pipeline node {node.id!r} names unknown port {node.port!r}") from exc
        contract = port_contract(port)
        if node.capability not in contract.capabilities:
            raise PipelineDefinitionError(
                f"pipeline node {node.id!r} names capability {node.capability!r} outside the {port.value!r} contract",
            )
        covered_ports.add(port.value)
    missing = [port.value for port in Port if port.value not in covered_ports]
    if missing:
        raise PipelineDefinitionError(f"pipeline definition must cover every closed port; missing: {', '.join(missing)}")
    return by_id


def _validate_edges(edges: Sequence[PipelineStepEdge], node_ids: set[str]) -> tuple[dict[str, str], dict[str, str]]:
    seen: set[tuple[str, str]] = set()
    successors: dict[str, str] = {}
    predecessors: dict[str, str] = {}
    for edge in edges:
        pair = (edge.source, edge.target)
        if pair in seen:
            raise PipelineDefinitionError(f"pipeline edge {edge.source!r} -> {edge.target!r} is duplicated")
        seen.add(pair)
        for endpoint in pair:
            if endpoint not in node_ids:
                raise PipelineDefinitionError(f"pipeline edge references unknown node {endpoint!r}")
        if edge.source == edge.target:
            raise PipelineDefinitionError(f"pipeline node {edge.source!r} cannot connect to itself")
        if edge.source in successors:
            raise PipelineDefinitionError(f"pipeline node {edge.source!r} has more than one successor")
        if edge.target in predecessors:
            raise PipelineDefinitionError(f"pipeline node {edge.target!r} has more than one predecessor")
        successors[edge.source] = edge.target
        predecessors[edge.target] = edge.source
    return successors, predecessors


def _ordered_node_ids(node_ids: set[str], successors: dict[str, str], predecessors: dict[str, str]) -> tuple[str, ...]:
    starts = sorted(node_id for node_id in node_ids if node_id not in predecessors)
    if len(starts) != 1:
        raise PipelineDefinitionError(f"pipeline definition must have exactly one chain start, found {len(starts)}")
    ordered: list[str] = []
    current: str | None = starts[0]
    while current is not None:
        ordered.append(current)
        current = successors.get(current)
    if len(ordered) != len(node_ids):
        unreachable = sorted(node_ids - set(ordered))
        raise PipelineDefinitionError(f"pipeline definition has unreachable nodes or a cycle: {', '.join(unreachable)}")
    return tuple(ordered)


def _canonical_digest(payload: Mapping[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return f"sha256:{hashlib.sha256(canonical.encode('utf-8')).hexdigest()}"


def _canonical_definition_payload(document: PipelineDefinitionDocument, ordered_nodes: Sequence[PipelineStep]) -> dict[str, Any]:
    return {
        "schema_version": document.schema_version,
        "id": document.id,
        "description": document.description,
        "nodes": [{"id": node.id, "port": node.port, "capability": node.capability} for node in ordered_nodes],
        "edges": sorted(
            ({"source": edge.source, "target": edge.target} for edge in document.edges),
            key=lambda edge: (edge["source"], edge["target"]),
        ),
    }


def validate_pipeline_definition_data(data: Any) -> PipelineDefinition:
    """Validate parsed pipeline definition data and return the typed definition."""
    try:
        document = PipelineDefinitionDocument.model_validate(data)
    except ValidationError as exc:
        raise PipelineDefinitionError(f"pipeline definition does not match the schema: {exc}") from exc
    if document.schema_version != PIPELINE_SCHEMA_VERSION:
        raise PipelineDefinitionError(
            f"unsupported pipeline definition schema_version {document.schema_version}; expected {PIPELINE_SCHEMA_VERSION}",
        )
    _require_text(document.id, "pipeline definition id must not be blank")
    _require_text(document.description, "pipeline definition description must not be blank")
    by_id = _validate_nodes(document.nodes)
    successors, predecessors = _validate_edges(document.edges, set(by_id))
    ordered_ids = _ordered_node_ids(set(by_id), successors, predecessors)
    ordered_nodes = tuple(by_id[node_id] for node_id in ordered_ids)
    payload = _canonical_definition_payload(document, ordered_nodes)
    return PipelineDefinition(
        id=document.id,
        description=document.description,
        nodes=ordered_nodes,
        edges=tuple(sorted(document.edges, key=lambda edge: (edge.source, edge.target))),
        digest=_canonical_digest(payload),
    )


def _parse_pipeline_definition_text(text: str, source: str) -> PipelineDefinition:
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise PipelineDefinitionError(f"{source} is not valid YAML: {exc}") from exc
    return validate_pipeline_definition_data(data)


def load_pipeline_definition(path: Path | None = None) -> PipelineDefinition:
    """Load and validate the committed reference pipeline definition (or *path*)."""
    resolved = path if path is not None else Path(__file__).with_name(PIPELINE_DEFINITION_FILE)
    try:
        text = resolved.read_text(encoding="utf-8")
    except OSError as exc:
        raise PipelineDefinitionError(f"cannot read pipeline definition {resolved}: {exc}") from exc
    return _parse_pipeline_definition_text(text, str(resolved))


def _alternate_manifest_payload(port: Port, *, proof_references: Sequence[Mapping[str, Any]] = ()) -> dict[str, Any]:
    """Derive the alternate manifest payload from the reference manifest payload.

    The alternate keeps the reference capability set and observability events and
    replaces only the adapter identity, digest and proof references.
    """
    payload = reference_manifest_payload(port)
    contract = port_contract(port)
    identifier = f"{ALTERNATE_BINDING_PREFIX}:{port.value}"
    digest = _canonical_digest(
        {
            "identifier": identifier,
            "version": contract.contract_version,
            "contract_version": contract.contract_version,
            "binding": "alternate",
        },
    )
    payload["adapter"] = {"identifier": identifier, "version": contract.contract_version, "digest": digest}
    payload["proof_references"] = [dict(proof) for proof in proof_references]
    return payload


def _alternate_manifest(port: Port, *, proof_references: Sequence[Mapping[str, Any]] = ()) -> CapabilityManifest:
    return load_capability_manifest(_alternate_manifest_payload(port, proof_references=proof_references))


def _manifest_governance_envelope(manifest: CapabilityManifest) -> GovernanceEnvelope:
    """Build a binding's governance envelope from its own manifest observability events."""
    return build_governance_envelope(manifest.port, manifest.observability_events)


def _alternate_adapter(port: Port, manifest: CapabilityManifest) -> AdapterUnderTest:
    """Build the reference-derived alternate adapter from its manifest and wire fixture.

    The manifest and captured-wire fixture are the alternate's own; the
    exercised capabilities, provenance table, fault and edge batteries, seeded
    credentials and observed fields are reused from the reference adapter.
    """
    probe_source = contract_reference_adapter(port)
    fixture = WireFixture(
        name=f"{ALTERNATE_BINDING_PREFIX}:{port.value}",
        request={"method": "GET", "path": f"/{port.value}/alternate", "body": None},
        response={"status": 200, "body": {"ok": True, "binding": "alternate"}},
    )
    return AdapterUnderTest(
        manifest=manifest,
        exercised_capabilities=probe_source.exercised_capabilities,
        governance_envelope=_manifest_governance_envelope(manifest),
        provenance_table=probe_source.provenance_table,
        fault_outcomes=probe_source.fault_outcomes,
        edge_outcomes=probe_source.edge_outcomes,
        wire_fixtures=(fixture,),
        wire_replays={fixture.name: WireReplayResult(request=fixture.request, response=fixture.response)},
        seeded_credentials=probe_source.seeded_credentials,
        observed_fields=probe_source.observed_fields,
    )


def _cell_binding_from_adapter(port: Port, level: str, adapter: AdapterUnderTest) -> CellBinding:
    manifest = adapter.manifest
    return CellBinding(
        port=port.value,
        level=level,
        adapter_identifier=manifest.adapter.identifier,
        adapter_version=manifest.adapter.version,
        adapter_digest=manifest.adapter.digest,
        manifest=manifest,
        exercised_capabilities=adapter.exercised_capabilities,
        governance_envelope=adapter.governance_envelope,
    )


def _validated_alternate_binding(port: Port) -> CellBinding:
    draft_manifest = _alternate_manifest(port)
    result = run_conformance_kit(_alternate_adapter(port, draft_manifest))
    if not result.passed:
        failed = ", ".join(component.value for component in result.failed_components)
        raise CellExecutionError(f"alternate binding for port {port.value!r} failed the conformance kit: {failed}")
    proof = proof_reference_from_kit_result(result).model_dump(mode="json")
    manifest = _alternate_manifest(port, proof_references=(proof,))
    return _cell_binding_from_adapter(port, ALTERNATE_LEVEL, _alternate_adapter(port, manifest))


@cache
def _port_bindings(port: Port) -> tuple[CellBinding, CellBinding]:
    reference_adapter = contract_reference_adapter(port)
    reference = _cell_binding_from_adapter(port, REFERENCE_LEVEL, reference_adapter)
    alternate = _validated_alternate_binding(port)
    return reference, alternate


def resolve_cell_binding(port: Port, level: str) -> CellBinding:
    """Resolve the validated reference or reference-derived alternate binding for *port* at *level*."""
    reference, alternate = _port_bindings(port)
    if level == REFERENCE_LEVEL:
        return reference
    if level == ALTERNATE_LEVEL:
        return alternate
    raise CellExecutionError(f"unknown cell binding level {level!r} for port {port.value!r}")


def cell_binding_assignment(cell: MatrixCell) -> tuple[tuple[str, str], ...]:
    """Return the full port-to-level binding assignment for a base or swap cell."""
    if cell.cell_class == "base":
        return tuple((port.value, REFERENCE_LEVEL) for port in Port)
    if cell.cell_class != "single_seam_swap":
        raise CellExecutionError(f"cell {cell.id!r} of class {cell.cell_class!r} has no binding-swap execution")
    if len(cell.ports) != 1:
        raise CellExecutionError(f"single-seam swap cell {cell.id!r} must swap exactly one port, swaps {len(cell.ports)}")
    swapped = cell.ports[0]
    if swapped not in {port.value for port in Port}:
        raise CellExecutionError(f"single-seam swap cell {cell.id!r} swaps unknown port {swapped!r}")
    return tuple((port.value, ALTERNATE_LEVEL if port.value == swapped else REFERENCE_LEVEL) for port in Port)


def _bindings_by_port(assignment: Sequence[tuple[str, str]]) -> dict[str, CellBinding]:
    return {port: resolve_cell_binding(Port(port), level) for port, level in assignment}


def _cell_governance_envelope(
    bindings_by_port: Mapping[str, CellBinding],
    used_ports: Sequence[str],
) -> CellGovernanceEnvelope:
    """Compose the exact canonical envelope of a cell from its selected bindings."""
    if not used_ports:
        raise CellExecutionError("cell governance envelope requires at least one used port")
    ordered_ports = tuple(port.value for port in Port if port.value in used_ports)
    if tuple(used_ports) != ordered_ports:
        raise CellExecutionError("cell governance envelope used ports must be unique and in closed-port order")
    return CellGovernanceEnvelope(
        schema=CELL_GOVERNANCE_ENVELOPE_SCHEMA,
        ports=tuple(PortGovernanceEnvelope(port=port, envelope=bindings_by_port[port].governance_envelope) for port in used_ports),
    )


def cell_governance_envelope_digest(envelope: CellGovernanceEnvelope) -> str:
    """Return the canonical sha256 digest of a cell governance envelope."""
    return _canonical_digest(envelope.to_canonical())


def canonical_governance_envelope_diff(
    base: CellGovernanceEnvelope,
    candidate: CellGovernanceEnvelope,
) -> tuple[str, ...]:
    """Return the path-qualified canonical diff between two cell governance envelopes."""
    return canonical_diff(base.to_canonical(), candidate.to_canonical())


def _used_ports(definition: PipelineDefinition) -> tuple[str, ...]:
    used = {node.port for node in definition.nodes}
    return tuple(port.value for port in Port if port.value in used)


@dataclass
class _CapabilityManifestView:
    """Mutable protocol view of a validated capability manifest for ``decide_binding``."""

    port: str
    contract_version: str
    supported_capabilities: frozenset[str]


def _manifest_view(manifest: CapabilityManifest) -> _CapabilityManifestView:
    return _CapabilityManifestView(
        port=manifest.port.value,
        contract_version=manifest.contract_version,
        supported_capabilities=manifest.supported_capabilities,
    )


def _execute_node(cell_id: str, node: PipelineStep, binding: CellBinding) -> CellNodeOutcome:
    contract_probe = run_capability_probe(binding.manifest, binding.exercised_capabilities)
    probe = PortCapabilityProbeResult(
        port=binding.manifest.port.value,
        contract_version=binding.manifest.contract_version,
        observed_capabilities=frozenset(contract_probe.exercised_capabilities),
        succeeded=True,
    )
    decision = decide_binding(_manifest_view(binding.manifest), probe, required_capabilities=(node.capability,))
    if not decision.eligible:
        raise CellExecutionError(
            f"cell {cell_id!r} node {node.id!r} could not bind port {node.port!r} capability {node.capability!r}: refusal {decision.refusal_code!r} from binding {binding.adapter_identifier!r}",
        )
    return CellNodeOutcome(
        node_id=node.id,
        port=node.port,
        capability=node.capability,
        binding_identifier=binding.adapter_identifier,
    )


def execute_cell(cell: MatrixCell, definition: PipelineDefinition) -> CellExecutionRecord:
    """Execute *definition* unchanged in *cell* with the cell's binding assignment."""
    assignment = cell_binding_assignment(cell)
    bindings_by_port = _bindings_by_port(assignment)
    outcomes = tuple(_execute_node(cell.id, node, bindings_by_port[node.port]) for node in definition.nodes)
    swapped_port = cell.ports[0] if cell.cell_class == "single_seam_swap" else None
    governance_envelope = _cell_governance_envelope(bindings_by_port, _used_ports(definition))
    return CellExecutionRecord(
        cell_id=cell.id,
        cell_class=cell.cell_class,
        swapped_port=swapped_port,
        assignment=assignment,
        pipeline_definition_id=definition.id,
        pipeline_definition_digest=definition.digest,
        governance_envelope=governance_envelope,
        governance_envelope_digest=cell_governance_envelope_digest(governance_envelope),
        bindings=tuple((port, level_binding.adapter_identifier) for port, level_binding in bindings_by_port.items()),
        node_outcomes=outcomes,
    )


def matrix_binding_cells(matrix: CellMatrix) -> tuple[MatrixCell, ...]:
    """Return the base cell and every single-seam-swap cell of *matrix* in order."""
    base = matrix.of_class("base")
    swaps = matrix.of_class("single_seam_swap")
    return (*base, *swaps)


def execute_matrix_cells(matrix: CellMatrix, definition: PipelineDefinition | None = None) -> tuple[CellExecutionRecord, ...]:
    """Execute the same pipeline definition in the base cell and each swap cell."""
    resolved_definition = definition if definition is not None else load_pipeline_definition()
    return tuple(execute_cell(cell, resolved_definition) for cell in matrix_binding_cells(matrix))


def _expected_bindings(assignment: Sequence[tuple[str, str]]) -> tuple[tuple[str, str], ...]:
    return tuple((port, resolve_cell_binding(Port(port), level).adapter_identifier) for port, level in assignment)


def _expected_node_outcomes(
    definition: PipelineDefinition,
    bindings: Sequence[tuple[str, str]],
) -> tuple[CellNodeOutcome, ...]:
    binding_by_port = dict(bindings)
    return tuple(
        CellNodeOutcome(
            node_id=node.id,
            port=node.port,
            capability=node.capability,
            binding_identifier=binding_by_port[node.port],
        )
        for node in definition.nodes
    )


def _assignment_evidence_problems(
    record: CellExecutionRecord,
    *,
    expected_class: str,
    expected_swapped_port: str | None,
    expected_assignment: tuple[tuple[str, str], ...],
) -> list[str]:
    label = "base cell execution" if expected_class == "base" else "swap cell execution"
    problems: list[str] = []
    if record.cell_class != expected_class:
        problems.append(f"{label} {record.cell_id!r} records cell class {record.cell_class!r}, expected {expected_class!r}")
    if record.swapped_port != expected_swapped_port:
        if expected_class == "base":
            problems.append(f"base cell execution {record.cell_id!r} must not swap a port, swaps {record.swapped_port!r}")
        else:
            problems.append(f"swap cell execution {record.cell_id!r} swaps port {record.swapped_port!r}, expected {expected_swapped_port!r}")
    if record.assignment != expected_assignment:
        if expected_class == "base":
            problems.append(f"base cell execution {record.cell_id!r} must select the reference binding for every port")
        else:
            problems.append(
                f"swap cell execution {record.cell_id!r} must swap exactly port {expected_swapped_port!r} and keep every other port on its reference binding",
            )
    return problems


def _record_evidence_problems(
    record: CellExecutionRecord,
    *,
    definition: PipelineDefinition,
    expected_class: str,
    expected_swapped_port: str | None,
    expected_assignment: tuple[tuple[str, str], ...],
) -> list[str]:
    label = "base cell execution" if expected_class == "base" else "swap cell execution"
    problems = _assignment_evidence_problems(
        record,
        expected_class=expected_class,
        expected_swapped_port=expected_swapped_port,
        expected_assignment=expected_assignment,
    )
    if record.pipeline_definition_id != definition.id:
        problems.append(
            f"{label} {record.cell_id!r} ran pipeline definition {record.pipeline_definition_id!r}, expected {definition.id!r}",
        )
    if record.pipeline_definition_digest != definition.digest:
        problems.append(
            f"{label} {record.cell_id!r} ran a pipeline definition digest {record.pipeline_definition_digest} that does not match {definition.digest}",
        )
    expected_bindings = _expected_bindings(expected_assignment)
    if record.bindings != expected_bindings:
        problems.append(f"{label} {record.cell_id!r} recorded bindings that do not match its assignment")
    expected_envelope = _cell_governance_envelope(
        _bindings_by_port(expected_assignment),
        _used_ports(definition),
    )
    if record.governance_envelope != expected_envelope:
        problems.append(f"{label} {record.cell_id!r} recorded a governance envelope that does not match its selected bindings")
    if record.governance_envelope_digest != cell_governance_envelope_digest(expected_envelope):
        problems.append(f"{label} {record.cell_id!r} recorded a governance-envelope digest that does not match its selected bindings")
    if not record.node_outcomes:
        problems.append(f"{label} {record.cell_id!r} recorded no pipeline node outcomes")
    elif tuple(record.node_outcomes) != _expected_node_outcomes(definition, expected_bindings):
        problems.append(f"{label} {record.cell_id!r} recorded pipeline node outcomes that do not match the executed definition and bindings")
    return problems


def _base_execution_problems(
    matrix: CellMatrix,
    records: Sequence[CellExecutionRecord],
    definition: PipelineDefinition,
) -> tuple[CellExecutionRecord | None, list[str]]:
    base_cells = matrix.of_class("base")
    problems: list[str] = []
    if len(base_cells) != 1:
        problems.append(f"cell execution proof requires exactly one base cell, found {len(base_cells)}")
    base_ids = {cell.id for cell in base_cells}
    base_records = [record for record in records if record.cell_id in base_ids]
    if len(base_records) != 1:
        problems.append(f"cell execution proof must record exactly one base cell execution, found {len(base_records)}")
        return None, problems
    base_record = base_records[0]
    problems.extend(
        _record_evidence_problems(
            base_record,
            definition=definition,
            expected_class="base",
            expected_swapped_port=None,
            expected_assignment=tuple((port.value, REFERENCE_LEVEL) for port in Port),
        ),
    )
    return base_record, problems


def _swap_record_problems(
    record: CellExecutionRecord | None,
    cell: MatrixCell,
    port: Port,
    base_record: CellExecutionRecord,
    definition: PipelineDefinition,
) -> list[str]:
    if record is None:
        return [f"cell execution proof is missing the single-seam-swap execution for cell {cell.id!r} (port {port.value!r})"]
    expected_assignment = tuple((candidate.value, ALTERNATE_LEVEL if candidate is port else REFERENCE_LEVEL) for candidate in Port)
    problems = _record_evidence_problems(
        record,
        definition=definition,
        expected_class="single_seam_swap",
        expected_swapped_port=port.value,
        expected_assignment=expected_assignment,
    )
    if record.pipeline_definition_id != base_record.pipeline_definition_id:
        problems.append(
            f"swap cell {cell.id!r} ran pipeline definition {record.pipeline_definition_id!r}; base cell {base_record.cell_id!r} ran {base_record.pipeline_definition_id!r}",
        )
    if record.pipeline_definition_digest != base_record.pipeline_definition_digest:
        problems.append(
            f"swap cell {cell.id!r} ran a changed pipeline definition: {record.pipeline_definition_digest} differs from base cell {base_record.cell_id!r} definition {base_record.pipeline_definition_digest}",
        )
    problems.extend(_swap_governance_envelope_problems(record, cell, base_record))
    problems.extend(_swap_binding_problems(record, cell, port.value, base_record))
    return problems


def _swap_governance_envelope_problems(
    record: CellExecutionRecord,
    cell: MatrixCell,
    base_record: CellExecutionRecord,
) -> list[str]:
    problems: list[str] = []
    envelope_diff = canonical_governance_envelope_diff(base_record.governance_envelope, record.governance_envelope)
    if envelope_diff:
        problems.append(f"swap cell {cell.id!r} governance-envelope diff is not empty: {'; '.join(envelope_diff)}")
    if record.governance_envelope_digest != base_record.governance_envelope_digest:
        problems.append(
            f"swap cell {cell.id!r} recorded envelope digest {record.governance_envelope_digest} differs from base cell {base_record.cell_id!r} envelope digest {base_record.governance_envelope_digest}",
        )
    return problems


def _swap_binding_problems(record: CellExecutionRecord, cell: MatrixCell, swapped_port: str, base_record: CellExecutionRecord) -> list[str]:
    swap_bindings = dict(record.bindings)
    base_bindings = dict(base_record.bindings)
    problems: list[str] = []
    if swap_bindings.get(swapped_port) == base_bindings.get(swapped_port):
        problems.append(f"swap cell {cell.id!r} did not select an alternate binding for swapped port {swapped_port!r}")
    for port, base_binding in base_bindings.items():
        if port == swapped_port:
            continue
        if swap_bindings.get(port) != base_binding:
            problems.append(
                f"swap cell {cell.id!r} changed the binding for non-swapped port {port!r}: {swap_bindings.get(port)!r} != base binding {base_binding!r}",
            )
    return problems


def cell_execution_problems(
    records: Sequence[CellExecutionRecord],
    matrix: CellMatrix,
    definition: PipelineDefinition,
) -> list[str]:
    """Return every ARCH-05 execution-proof problem; empty means the proof passes.

    The proof asserts that the base cell and each single-seam-swap cell ran the
    identical pipeline definition unchanged, that the path-qualified canonical
    governance-envelope diff between the base cell and every single-seam-swap
    cell is empty, and that every closed port has a swap cell whose execution
    swaps exactly that port's binding to its reference-derived alternate while
    leaving the others on the reference binding. Every recorded binding map,
    governance envelope, governance-envelope digest and pipeline node outcome
    must match the definition and assignment it claims. This proof compares
    binding identity, definition digest, envelope diff, envelope digest and node
    outcomes; it does not claim that the alternate is an independently
    implemented adapter.
    """
    base_record, problems = _base_execution_problems(matrix, records, definition)
    record_by_id: dict[str, CellExecutionRecord] = {}
    for record in records:
        if record.cell_id in record_by_id:
            problems.append(f"cell execution proof records cell {record.cell_id!r} more than once")
        record_by_id[record.cell_id] = record
    swap_cells = matrix.of_class("single_seam_swap")
    binding_cell_ids = {cell.id for cell in matrix_binding_cells(matrix)}
    problems.extend(f"cell execution proof records unknown binding cell {record.cell_id!r}" for record in records if record.cell_id not in binding_cell_ids)
    if base_record is None:
        problems.extend(f"cell execution proof cannot pair swap cell {cell.id!r} without a base cell execution" for cell in swap_cells)
        return problems
    for port in Port:
        port_cells = [cell for cell in swap_cells if cell.ports == (port.value,)]
        if not port_cells:
            problems.append(f"cell execution proof requires a single-seam-swap cell for port {port.value!r}")
        for cell in port_cells:
            problems.extend(_swap_record_problems(record_by_id.get(cell.id), cell, port, base_record, definition))
    return problems


__all__ = [
    "ALTERNATE_BINDING_PREFIX",
    "CELL_GOVERNANCE_ENVELOPE_SCHEMA",
    "PIPELINE_DEFINITION_FILE",
    "PIPELINE_SCHEMA_VERSION",
    "CellBinding",
    "CellExecutionError",
    "CellExecutionRecord",
    "CellGovernanceEnvelope",
    "CellNodeOutcome",
    "PipelineDefinition",
    "PipelineDefinitionError",
    "PipelineStep",
    "PipelineStepEdge",
    "PortGovernanceEnvelope",
    "canonical_governance_envelope_diff",
    "cell_binding_assignment",
    "cell_execution_problems",
    "cell_governance_envelope_digest",
    "execute_cell",
    "execute_matrix_cells",
    "load_pipeline_definition",
    "matrix_binding_cells",
    "resolve_cell_binding",
    "validate_pipeline_definition_data",
]
