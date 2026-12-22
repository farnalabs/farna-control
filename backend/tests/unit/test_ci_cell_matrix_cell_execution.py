"""Unit tests for the ARCH-05 cell execution proof and reference pipeline definition."""

from __future__ import annotations

import copy
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import yaml

from farna.ci_cell_matrix import CellMatrix, MatrixCell, build_matrix, load_definition
from farna.ci_cell_matrix import cell_execution as cell_execution_module
from farna.ci_cell_matrix.cell_execution import (
    ALTERNATE_BINDING_PREFIX,
    CELL_GOVERNANCE_ENVELOPE_SCHEMA,
    CellExecutionError,
    PipelineDefinitionError,
    canonical_governance_envelope_diff,
    cell_binding_assignment,
    cell_execution_problems,
    cell_governance_envelope_digest,
    execute_cell,
    execute_matrix_cells,
    load_pipeline_definition,
    resolve_cell_binding,
    validate_pipeline_definition_data,
)
from farna.core.capability_manifest import Port, load_capability_manifest, port_contract
from farna.core.conformance_kit import KitComponent, contract_reference_adapter
from farna.version_manifest import load_manifest

for _parent in Path(__file__).resolve().parents:
    if (_parent / "scripts" / "generate_ci_cell_matrix.py").exists():
        REPO_ROOT = _parent
        break
else:
    raise RuntimeError("Could not find repo root (scripts/generate_ci_cell_matrix.py)")

PIPELINE_DEFINITION_PATH = REPO_ROOT / "backend" / "src" / "farna" / "ci_cell_matrix" / "pipeline_definition.yaml"


def _definition_data() -> dict[str, Any]:
    data = yaml.safe_load(PIPELINE_DEFINITION_PATH.read_text(encoding="utf-8"))
    assert isinstance(data, dict), "pipeline definition YAML must parse to a mapping"
    return copy.deepcopy(data)


def _generated_matrix():
    definition = load_definition()
    manifest = load_manifest()
    return build_matrix(definition, manifest)


def _cell_by_id(cell_id: str) -> MatrixCell:
    return next(cell for cell in _generated_matrix().cells if cell.id == cell_id)


def _swap_records() -> tuple[list, object]:
    matrix = _generated_matrix()
    definition = load_pipeline_definition()
    return list(execute_matrix_cells(matrix, definition)), definition


# ---------------------------------------------------------------------------
# Reference pipeline definition
# ---------------------------------------------------------------------------


def test_packaged_pipeline_definition_covers_every_port_with_binding_agnostic_nodes() -> None:
    definition = load_pipeline_definition()

    assert definition.id == "beta-reference-stack-governed-ticket-to-pr"
    assert definition.digest.startswith("sha256:")
    assert len(definition.digest) == len("sha256:") + 64
    assert {node.port for node in definition.nodes} == {port.value for port in Port}
    for node in definition.nodes:
        contract = port_contract(Port(node.port))
        assert node.capability in contract.capabilities
    assert len(definition.edges) == len(definition.nodes) - 1
    chain_targets = {edge.source for edge in definition.edges}
    assert chain_targets == {node.id for node in definition.nodes[:-1]}


def _mutate_definition(case: str) -> dict[str, Any]:
    data = _definition_data()
    nodes = data["nodes"]
    edges = data["edges"]
    if case == "schema_version":
        data["schema_version"] = 2
    elif case == "missing_field":
        data.pop("description")
    elif case == "extra_node_field":
        nodes[0]["binding"] = "reference"
    elif case == "blank_id":
        data["id"] = "  "
    elif case == "blank_description":
        data["description"] = " "
    elif case == "no_nodes":
        data["nodes"] = []
        data["edges"] = []
    elif case == "duplicate_node":
        nodes.append(copy.deepcopy(nodes[0]))
    elif case == "blank_node_id":
        nodes[0]["id"] = " "
    elif case == "unknown_port":
        nodes[0]["port"] = "mystery_port"
    elif case == "outside_capability":
        nodes[0]["capability"] = "policy.evaluate"
    elif case == "missing_port":
        data["nodes"] = [node for node in nodes if node["port"] != "source_host"]
        data["edges"] = []
    elif case == "missing_edge":
        edges.pop()
    elif case == "no_chain_start":
        node_ids = [node["id"] for node in nodes]
        data["edges"] = [{"source": node_ids[index], "target": node_ids[index + 1 if index % 2 == 0 else index - 1]} for index in range(len(node_ids))]
    elif case == "cycle_component":
        node_ids = [node["id"] for node in nodes]
        data["edges"] = [
            {"source": node_ids[0], "target": node_ids[1]},
            {"source": node_ids[1], "target": node_ids[0]},
            *({"source": node_ids[index], "target": node_ids[index + 1]} for index in range(2, len(node_ids) - 1)),
        ]
    elif case == "duplicate_edge":
        edges[1] = copy.deepcopy(edges[0])
    elif case == "unknown_endpoint":
        edges[-1]["target"] = "mystery-node"
    elif case == "self_edge":
        edges[-1]["target"] = edges[-1]["source"]
    elif case == "two_successors":
        edges[2]["source"] = edges[0]["source"]
    elif case == "two_predecessors":
        edges[2]["target"] = edges[0]["target"]
    else:
        raise AssertionError(case)
    return data


_DEFINITION_REJECTION_CASES = [
    ("schema_version", "unsupported pipeline definition schema_version"),
    ("missing_field", "does not match the schema"),
    ("extra_node_field", "does not match the schema"),
    ("blank_id", "pipeline definition id must not be blank"),
    ("blank_description", "pipeline definition description must not be blank"),
    ("no_nodes", "must declare at least one node"),
    ("duplicate_node", "pipeline node ids must be unique"),
    ("blank_node_id", "pipeline node id must not be blank"),
    ("unknown_port", "names unknown port"),
    ("outside_capability", "outside the 'tracker' contract"),
    ("missing_port", "must cover every closed port"),
    ("missing_edge", "must have exactly one chain start, found 2"),
    ("no_chain_start", "must have exactly one chain start, found 0"),
    ("cycle_component", "unreachable nodes or a cycle"),
    ("duplicate_edge", "is duplicated"),
    ("unknown_endpoint", "references unknown node"),
    ("self_edge", "cannot connect to itself"),
    ("two_successors", "has more than one successor"),
    ("two_predecessors", "has more than one predecessor"),
]


@pytest.mark.parametrize(
    ("case", "match"),
    _DEFINITION_REJECTION_CASES,
    ids=[case for case, _match in _DEFINITION_REJECTION_CASES],
)
def test_validate_pipeline_definition_rejects_bad_definitions(case: str, match: str) -> None:
    with pytest.raises(PipelineDefinitionError, match=match):
        validate_pipeline_definition_data(_mutate_definition(case))


def test_load_pipeline_definition_reports_unreadable_and_malformed_files(tmp_path: Path) -> None:
    with pytest.raises(PipelineDefinitionError, match="cannot read pipeline definition"):
        load_pipeline_definition(tmp_path / "missing.yaml")

    bad_yaml = tmp_path / "bad.yaml"
    bad_yaml.write_text("nodes: [\n", encoding="utf-8")
    with pytest.raises(PipelineDefinitionError, match="is not valid YAML"):
        load_pipeline_definition(bad_yaml)


# ---------------------------------------------------------------------------
# Cell binding assignment and binding selection
# ---------------------------------------------------------------------------


def test_cell_binding_assignment_base_and_swap_and_rejections() -> None:
    base = _cell_by_id("beta-reference-stack-base")
    swap = _cell_by_id("swap-tracker")

    assert cell_binding_assignment(base) == tuple((port.value, "reference") for port in Port)
    assignment = dict(cell_binding_assignment(swap))
    assert assignment["tracker"] == "alternate"
    assert {port: level for port, level in assignment.items() if port != "tracker"} == {port.value: "reference" for port in Port if port is not Port.TRACKER}

    with pytest.raises(CellExecutionError, match="has no binding-swap execution"):
        cell_binding_assignment(_cell_by_id("pairwise-01"))
    with pytest.raises(CellExecutionError, match="must swap exactly one port, swaps 0"):
        cell_binding_assignment(MatrixCell(id="swap-none", cell_class="single_seam_swap", description="", ports=()))
    with pytest.raises(CellExecutionError, match="must swap exactly one port, swaps 2"):
        cell_binding_assignment(MatrixCell(id="swap-two", cell_class="single_seam_swap", description="", ports=("tracker", "source_host")))
    with pytest.raises(CellExecutionError, match="swaps unknown port"):
        cell_binding_assignment(MatrixCell(id="swap-unknown", cell_class="single_seam_swap", description="", ports=("mystery_port",)))


def test_resolve_cell_binding_selects_distinct_validated_reference_and_alternate_bindings() -> None:
    for port in Port:
        reference = resolve_cell_binding(port, "reference")
        alternate = resolve_cell_binding(port, "alternate")
        assert reference.level == "reference"
        assert alternate.level == "alternate"
        assert reference.adapter_identifier == f"contract-reference:{port.value}"
        assert alternate.adapter_identifier == f"{ALTERNATE_BINDING_PREFIX}:{port.value}"
        assert reference.adapter_identifier != alternate.adapter_identifier
        assert reference.adapter_digest != alternate.adapter_digest
        assert reference.manifest.supported_capabilities == alternate.manifest.supported_capabilities
        assert reference.governance_envelope == alternate.governance_envelope

    with pytest.raises(CellExecutionError, match="unknown cell binding level"):
        resolve_cell_binding(Port.TRACKER, "mystery")


def test_alternate_binding_is_a_reference_derived_contract_reference_fixture() -> None:
    for port in Port:
        reference = resolve_cell_binding(port, "reference")
        alternate = resolve_cell_binding(port, "alternate")
        assert alternate.manifest.contract_version == reference.manifest.contract_version
        assert alternate.manifest.required_capabilities == reference.manifest.required_capabilities
        assert alternate.manifest.optional_capabilities == reference.manifest.optional_capabilities
        assert alternate.manifest.observability_events == reference.manifest.observability_events
        assert alternate.manifest.adapter.identifier == f"{ALTERNATE_BINDING_PREFIX}:{port.value}"
        assert alternate.manifest.adapter.digest != reference.manifest.adapter.digest
        assert len(alternate.manifest.proof_references) == 1
        proof = alternate.manifest.proof_references[0]
        assert proof.kind == "conformance_kit"
        assert proof.passed
        assert proof.adapter_digest == alternate.manifest.adapter.digest
        assert proof.adapter_digest != reference.manifest.proof_references[0].adapter_digest
        alternate_adapter = cell_execution_module._alternate_adapter(port, alternate.manifest)
        reference_adapter = contract_reference_adapter(port)
        assert alternate_adapter.wire_fixtures[0].name != reference_adapter.wire_fixtures[0].name
        assert alternate_adapter.exercised_capabilities == reference_adapter.exercised_capabilities
        assert alternate_adapter.provenance_table == reference_adapter.provenance_table
        assert alternate_adapter.fault_outcomes == reference_adapter.fault_outcomes
        assert alternate_adapter.edge_outcomes == reference_adapter.edge_outcomes


# ---------------------------------------------------------------------------
# Cell execution and ARCH-05 proof
# ---------------------------------------------------------------------------


def test_cell_execution_runs_the_identical_definition_unchanged_in_base_and_every_swap_cell() -> None:
    matrix = _generated_matrix()
    definition = load_pipeline_definition()
    records = execute_matrix_cells(matrix, definition)

    assert not cell_execution_problems(records, matrix, definition)
    assert len(records) == 1 + len(Port)
    base = records[0]
    assert base.cell_id == matrix.of_class("base")[0].id
    assert base.cell_class == "base"
    assert base.pipeline_definition_id == definition.id
    assert base.pipeline_definition_digest == definition.digest
    assert base.assignment == tuple((port.value, "reference") for port in Port)
    base_bindings = dict(base.bindings)
    assert len(base.node_outcomes) == len(definition.nodes)
    assert tuple(outcome.node_id for outcome in base.node_outcomes) == tuple(node.id for node in definition.nodes)

    for port in Port:
        swap_record = next(record for record in records if record.cell_id == f"swap-{port.value}")
        swap_bindings = dict(swap_record.bindings)
        assert swap_record.pipeline_definition_digest == base.pipeline_definition_digest
        assert swap_record.governance_envelope_digest == base.governance_envelope_digest
        assert not canonical_governance_envelope_diff(base.governance_envelope, swap_record.governance_envelope)
        assert swap_bindings[port.value] == f"{ALTERNATE_BINDING_PREFIX}:{port.value}"
        for other in Port:
            if other is port:
                continue
            assert swap_bindings[other.value] == base_bindings[other.value]
        assert [outcome.binding_identifier for outcome in swap_record.node_outcomes] == [swap_bindings[node.port] for node in definition.nodes]


def test_cell_execution_proof_rejects_a_changed_definition_between_base_and_swap() -> None:
    matrix = _generated_matrix()
    original = load_pipeline_definition()
    records = list(execute_matrix_cells(matrix, original))
    changed_data = _definition_data()
    changed_data["nodes"][-1]["capability"] = "ticket.write"
    changed = validate_pipeline_definition_data(changed_data)
    assert changed.digest != original.digest

    changed_record = execute_cell(_cell_by_id("swap-tracker"), changed)
    mutated = [changed_record if record.cell_id == "swap-tracker" else record for record in records]
    problems = cell_execution_problems(mutated, matrix, original)

    assert any("ran a changed pipeline definition" in problem for problem in problems)
    assert any(changed.digest in problem for problem in problems)


def test_cell_execution_proof_rejects_missing_swap_and_base_records() -> None:
    matrix = _generated_matrix()
    records, definition = _swap_records()

    without_swap = [record for record in records if record.cell_id != "swap-tracker"]
    problems = cell_execution_problems(without_swap, matrix, definition)
    assert any("missing the single-seam-swap execution for cell 'swap-tracker'" in problem for problem in problems)

    without_base = [record for record in records if record.cell_class != "base"]
    base_problems = cell_execution_problems(without_base, matrix, definition)
    assert any("must record exactly one base cell execution, found 0" in problem for problem in base_problems)
    assert any("cannot pair swap cell 'swap-tracker' without a base cell execution" in problem for problem in base_problems)

    swapped_cell = _cell_by_id("swap-tracker")
    trimmed_matrix = CellMatrix(cells=tuple(cell for cell in matrix.cells if cell.id != swapped_cell.id))
    trimmed_records = [record for record in records if record.cell_id != swapped_cell.id]
    missing_cell_problems = cell_execution_problems(trimmed_records, trimmed_matrix, definition)
    assert any("requires a single-seam-swap cell for port 'tracker'" in problem for problem in missing_cell_problems)


def test_cell_execution_proof_rejects_mismatched_swap_and_base_records() -> None:
    matrix = _generated_matrix()
    records, definition = _swap_records()
    base = next(record for record in records if record.cell_class == "base")
    swap = next(record for record in records if record.cell_id == "swap-tracker")

    def _mutate_swap(**changes: Any) -> list:
        return [replace(swap, **changes) if record.cell_id == "swap-tracker" else record for record in records]

    envelope_problems = cell_execution_problems(_mutate_swap(governance_envelope_digest="sha256:" + "0" * 64), matrix, definition)
    assert any("recorded envelope digest" in problem for problem in envelope_problems)
    assert any("recorded a governance-envelope digest that does not match its selected bindings" in problem for problem in envelope_problems)

    outcomes_problems = cell_execution_problems(_mutate_swap(node_outcomes=()), matrix, definition)
    assert any("recorded no pipeline node outcomes" in problem for problem in outcomes_problems)

    reference_outcomes = tuple(replace(outcome, binding_identifier=dict(base.bindings)[outcome.port]) for outcome in swap.node_outcomes)
    wrong_outcome_problems = cell_execution_problems(_mutate_swap(node_outcomes=reference_outcomes), matrix, definition)
    assert any("recorded pipeline node outcomes that do not match the executed definition and bindings" in problem for problem in wrong_outcome_problems)

    no_swap_problems = cell_execution_problems(_mutate_swap(bindings=base.bindings), matrix, definition)
    assert any("did not select an alternate binding for swapped port 'tracker'" in problem for problem in no_swap_problems)

    non_swapped_bindings = tuple((port, "alternate-contract-reference:source_host" if port == "source_host" else binding) for port, binding in swap.bindings)
    non_swapped_problems = cell_execution_problems(_mutate_swap(bindings=non_swapped_bindings), matrix, definition)
    assert any("changed the binding for non-swapped port 'source_host'" in problem for problem in non_swapped_problems)

    assignment_problems = cell_execution_problems(_mutate_swap(assignment=tuple((port.value, "reference") for port in Port)), matrix, definition)
    assert any("must swap exactly port 'tracker'" in problem for problem in assignment_problems)

    port_problems = cell_execution_problems(_mutate_swap(swapped_port="source_host"), matrix, definition)
    assert any("swaps port 'source_host', expected 'tracker'" in problem for problem in port_problems)

    class_problems = cell_execution_problems(_mutate_swap(cell_class="base"), matrix, definition)
    assert any("records cell class 'base', expected 'single_seam_swap'" in problem for problem in class_problems)

    duplicate_problems = cell_execution_problems([*records, swap], matrix, definition)
    assert any("records cell 'swap-tracker' more than once" in problem for problem in duplicate_problems)

    unknown_problems = cell_execution_problems([*records, replace(swap, cell_id="pairwise-01")], matrix, definition)
    assert any("records unknown binding cell 'pairwise-01'" in problem for problem in unknown_problems)

    bad_base = replace(base, cell_class="single_seam_swap", swapped_port="tracker", assignment=tuple((port.value, "alternate") for port in Port), node_outcomes=(), bindings=())
    bad_base_records = [bad_base if record.cell_class == "base" else record for record in records]
    bad_base_problems = cell_execution_problems(bad_base_records, matrix, definition)
    assert any("records cell class 'single_seam_swap', expected 'base'" in problem for problem in bad_base_problems)
    assert any("must not swap a port, swaps 'tracker'" in problem for problem in bad_base_problems)
    assert any("must select the reference binding for every port" in problem for problem in bad_base_problems)
    assert any("recorded no pipeline node outcomes" in problem for problem in bad_base_problems)
    assert any("recorded bindings that do not match its assignment" in problem for problem in bad_base_problems)


def test_execute_matrix_cells_uses_the_packaged_definition_by_default() -> None:
    matrix = _generated_matrix()

    default_records = execute_matrix_cells(matrix)
    explicit_records = execute_matrix_cells(matrix, load_pipeline_definition())

    assert default_records == explicit_records


def test_execute_cell_fails_closed_when_a_selected_binding_lacks_a_node_capability(monkeypatch: pytest.MonkeyPatch) -> None:
    cell = _cell_by_id("swap-tracker")
    definition = load_pipeline_definition()
    original_resolve = resolve_cell_binding

    def _reduced_resolve(port: Port, level: str):
        binding = original_resolve(port, level)
        if port is not Port.TRACKER or level != "alternate":
            return binding
        payload = binding.manifest.model_dump(mode="json")
        payload["required_capabilities"] = [capability for capability in payload["required_capabilities"] if capability != "ticket.link"]
        payload["optional_capabilities"] = [capability for capability in payload["optional_capabilities"] if capability != "ticket.link"]
        reduced = load_capability_manifest(payload)
        return replace(binding, manifest=reduced, exercised_capabilities=tuple(sorted(reduced.supported_capabilities)))

    monkeypatch.setattr(cell_execution_module, "resolve_cell_binding", _reduced_resolve)

    with pytest.raises(CellExecutionError, match=r"could not bind port 'tracker' capability 'ticket\.link'"):
        execute_cell(cell, definition)


def test_alternate_binding_fails_closed_when_the_conformance_kit_rejects_it(monkeypatch: pytest.MonkeyPatch) -> None:
    class _RejectedKitResult:
        passed = False
        failed_components = (KitComponent.CAPABILITY_PROBE,)

    monkeypatch.setattr(cell_execution_module, "run_conformance_kit", lambda _adapter: _RejectedKitResult())
    cell_execution_module._port_bindings.cache_clear()
    try:
        with pytest.raises(CellExecutionError, match="alternate binding for port 'tracker' failed the conformance kit: capability_probe"):
            resolve_cell_binding(Port.TRACKER, "alternate")
    finally:
        cell_execution_module._port_bindings.cache_clear()


def test_cell_execution_proof_rejects_definition_id_mismatch_and_missing_base_cell() -> None:
    matrix = _generated_matrix()
    records, definition = _swap_records()
    swap = next(record for record in records if record.cell_id == "swap-tracker")
    mutated = [replace(swap, pipeline_definition_id="other-pipeline") if record.cell_id == "swap-tracker" else record for record in records]

    id_problems = cell_execution_problems(mutated, matrix, definition)
    assert any("ran pipeline definition 'other-pipeline', expected" in problem for problem in id_problems)
    assert any("ran pipeline definition 'other-pipeline'; base cell" in problem for problem in id_problems)

    swap_only = CellMatrix(cells=tuple(cell for cell in matrix.cells if cell.cell_class != "base"))
    swap_records = [record for record in records if record.cell_class != "base"]
    no_base_problems = cell_execution_problems(swap_records, swap_only, definition)
    assert any("requires exactly one base cell, found 0" in problem for problem in no_base_problems)


# ---------------------------------------------------------------------------
# Canonical governance-envelope diff and cell-level negative controls
# ---------------------------------------------------------------------------


def _tracker_port_index() -> int:
    return tuple(port.value for port in Port).index(Port.TRACKER.value)


def _mutated_swap_envelope_records(
    records: list,
    *,
    tracker_envelope: Any,
    governance_envelope_digest: str | None = None,
) -> list:
    swap = next(record for record in records if record.cell_id == "swap-tracker")
    tracker_index = _tracker_port_index()
    ports = tuple(replace(entry, envelope=tracker_envelope) if index == tracker_index else entry for index, entry in enumerate(swap.governance_envelope.ports))
    envelope = replace(swap.governance_envelope, ports=ports)
    changes: dict[str, Any] = {"governance_envelope": envelope}
    if governance_envelope_digest is not None:
        changes["governance_envelope_digest"] = governance_envelope_digest
    mutated = replace(swap, **changes)
    return [mutated if record.cell_id == "swap-tracker" else record for record in records]


def test_canonical_cell_governance_envelope_preserves_port_attribution_and_field_order() -> None:
    records, _definition = _swap_records()
    base = next(record for record in records if record.cell_class == "base")
    swap = next(record for record in records if record.cell_id == "swap-tracker")

    assert base.governance_envelope == swap.governance_envelope
    assert cell_governance_envelope_digest(base.governance_envelope) == base.governance_envelope_digest
    canonical = base.governance_envelope.to_canonical()
    assert canonical["schema"] == CELL_GOVERNANCE_ENVELOPE_SCHEMA
    assert tuple(entry["port"] for entry in canonical["ports"]) == tuple(port.value for port in Port)
    tracker_index = _tracker_port_index()
    tracker_envelope = base.governance_envelope.ports[tracker_index].envelope
    duplicated_markers = replace(
        tracker_envelope,
        redaction_markers=(*tracker_envelope.redaction_markers, tracker_envelope.redaction_markers[0]),
    )
    mutated_markers = replace(
        base.governance_envelope,
        ports=tuple(replace(entry, envelope=duplicated_markers) if index == tracker_index else entry for index, entry in enumerate(base.governance_envelope.ports)),
    )
    mutated_schema = replace(base.governance_envelope, schema="farna.governance-envelope/9.9")
    mutated_port = replace(
        base.governance_envelope,
        ports=tuple(replace(entry, port="drifted_port") if index == tracker_index else entry for index, entry in enumerate(base.governance_envelope.ports)),
    )

    marker_diff = canonical_governance_envelope_diff(base.governance_envelope, mutated_markers)
    schema_diff = canonical_governance_envelope_diff(base.governance_envelope, mutated_schema)
    port_diff = canonical_governance_envelope_diff(base.governance_envelope, mutated_port)

    assert any(f"ports[{tracker_index}].envelope.redaction_markers" in diagnostic for diagnostic in marker_diff)
    assert any(diagnostic.startswith("schema: expected") for diagnostic in schema_diff)
    assert any(f"ports[{tracker_index}].port" in diagnostic for diagnostic in port_diff)
    assert cell_governance_envelope_digest(mutated_markers) != base.governance_envelope_digest


def test_cell_governance_envelope_requires_used_ports_in_closed_port_order() -> None:
    with pytest.raises(CellExecutionError, match="requires at least one used port"):
        cell_execution_module._cell_governance_envelope({}, ())
    with pytest.raises(CellExecutionError, match="must be unique and in closed-port order"):
        cell_execution_module._cell_governance_envelope({}, (Port.TRACKER.value, Port.AGENT_RUNTIME.value))
    with pytest.raises(CellExecutionError, match="must be unique and in closed-port order"):
        cell_execution_module._cell_governance_envelope({}, (Port.TRACKER.value, Port.TRACKER.value))


def test_cell_execution_proof_rejects_renamed_event_dropped_causal_identifier_and_reordered_causal_records() -> None:
    matrix = _generated_matrix()
    records, definition = _swap_records()
    swap = next(record for record in records if record.cell_id == "swap-tracker")
    tracker_index = _tracker_port_index()
    tracker = swap.governance_envelope.ports[tracker_index].envelope
    events = tracker.events
    cases = (
        (
            "renamed",
            replace(tracker, events=(replace(events[0], name="tracker.event.renamed"), *events[1:])),
            f"ports[{tracker_index}].envelope.events[0].name",
        ),
        (
            "dropped",
            replace(tracker, events=(events[0], replace(events[1], causal_identifier=None), *events[2:])),
            f"ports[{tracker_index}].envelope.events[1].causal_identifier",
        ),
        (
            "reordered",
            replace(tracker, events=(events[1], events[0], *events[2:])),
            f"ports[{tracker_index}].envelope.events[0].identifier",
        ),
    )
    for label, mutated_tracker, expected_fragment in cases:
        mutated_records = _mutated_swap_envelope_records(records, tracker_envelope=mutated_tracker)
        problems = cell_execution_problems(mutated_records, matrix, definition)
        assert any("governance-envelope diff is not empty" in problem for problem in problems), label
        assert any(expected_fragment in problem for problem in problems), label
        assert any("recorded a governance envelope that does not match its selected bindings" in problem for problem in problems), label


def test_cell_execution_proof_rejects_envelope_diff_even_when_digest_matches_base() -> None:
    matrix = _generated_matrix()
    records, definition = _swap_records()
    base = next(record for record in records if record.cell_class == "base")
    swap = next(record for record in records if record.cell_id == "swap-tracker")
    tracker_index = _tracker_port_index()
    tracker = swap.governance_envelope.ports[tracker_index].envelope
    mutated_tracker = replace(tracker, policy_decisions=("allow",))
    mutated_records = _mutated_swap_envelope_records(
        records,
        tracker_envelope=mutated_tracker,
        governance_envelope_digest=base.governance_envelope_digest,
    )

    problems = cell_execution_problems(mutated_records, matrix, definition)

    assert any(f"ports[{tracker_index}].envelope.policy_decisions" in problem for problem in problems)
    assert any("governance-envelope diff is not empty" in problem for problem in problems)
    assert any("recorded a governance envelope that does not match its selected bindings" in problem for problem in problems)
