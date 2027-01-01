"""Unit tests for the generated CI cell matrix and its meta-check."""

from __future__ import annotations

import copy
import importlib.util
import sys
from collections.abc import Callable
from dataclasses import replace
from itertools import product
from pathlib import Path
from typing import Any

import pytest
import yaml

from farna.ci_cell_matrix import (
    ALTERNATE_LEVEL,
    CELL_CLASSES,
    LEVELS,
    REFERENCE_LEVEL,
    REQUIRED_NEGATIVE_CONTROL_KINDS,
    CellMatrix,
    LiveParityEntry,
    MatrixCell,
    MatrixDefinition,
    MatrixDefinitionError,
    build_matrix,
    interacting_pairs,
    interacting_ports,
    load_definition,
    load_definition_file,
    meta_check_problems,
    pairwise_coverage_gaps,
    pairwise_covering_array,
    validate_definition_data,
)
from farna.ci_cell_matrix.cell_execution import CellExecutionError, PipelineDefinitionError, execute_matrix_cells
from farna.ci_cell_matrix.live_parity import LiveParityError
from farna.core.capability_manifest import Port
from farna.version_manifest import VersionManifest, load_manifest

for _parent in Path(__file__).resolve().parents:
    if (_parent / "scripts" / "generate_ci_cell_matrix.py").exists():
        REPO_ROOT = _parent
        break
else:
    raise RuntimeError("Could not find repo root (scripts/generate_ci_cell_matrix.py)")

DEFINITION_PATH = REPO_ROOT / "backend" / "src" / "farna" / "ci_cell_matrix" / "matrix.yaml"
DOCS_PATH = REPO_ROOT / "docs" / "ci-cell-matrix.md"
MANIFEST_PATH = REPO_ROOT / "backend" / "src" / "farna" / "version_manifest" / "manifest.yaml"
GENERATOR_PATH = REPO_ROOT / "scripts" / "generate_ci_cell_matrix.py"


def _load_generator():
    spec = importlib.util.spec_from_file_location("generate_ci_cell_matrix_under_test", GENERATOR_PATH)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {GENERATOR_PATH}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


GENERATOR = _load_generator()
GENERATED_BEGIN = GENERATOR.GENERATED_BEGIN
GENERATED_END = GENERATOR.GENERATED_END


def _definition_data() -> dict[str, Any]:
    data = yaml.safe_load(DEFINITION_PATH.read_text(encoding="utf-8"))
    assert isinstance(data, dict), "matrix definition YAML must parse to a mapping"
    return copy.deepcopy(data)


def _manifest() -> VersionManifest:
    return load_manifest()


def _generated_matrix() -> tuple[MatrixDefinition, VersionManifest, CellMatrix]:
    definition, manifest, matrix = GENERATOR.load_generated_matrix()
    return definition, manifest, matrix


def _matrix_with(cells: tuple[MatrixCell, ...]) -> CellMatrix:
    return CellMatrix(cells=cells)


def _replace_cells(matrix: CellMatrix, mutate: Callable[[list[MatrixCell]], list[MatrixCell]]) -> CellMatrix:
    return CellMatrix(cells=tuple(mutate(list(matrix.cells))))


def _hand_edit_cell_row(text: str) -> str:
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if line.startswith("| swap-tracker |"):
            edited = line.replace(" | tracker |", " | edited_port |")
            assert edited != line, "the swap-tracker row no longer contains its port cell"
            lines[index] = edited
            suffix = "\n" if text.endswith("\n") else ""
            return "\n".join(lines) + suffix
    raise AssertionError("generated cells do not contain the swap-tracker row")


# ---------------------------------------------------------------------------
# Definition loading and validation
# ---------------------------------------------------------------------------


def test_packaged_definition_loads_closed_ports_seams_and_controls() -> None:
    definition = load_definition()

    assert definition.schema_version == 1
    covered = {port for path in definition.run_paths for port in path.ports}
    assert covered == {port.value for port in Port}
    live = {(entry.port, entry.seam, entry.binding) for entry in definition.live_parity}
    assert live == {
        ("agent_runtime", "runtime", None),
        ("model_endpoint", "gateway", "direct-provider-endpoint"),
        ("model_endpoint", "gateway", "external-gateway-endpoint"),
    }
    kinds = tuple(entry.kind for entry in definition.negative_controls)
    assert sorted(kinds) == sorted(REQUIRED_NEGATIVE_CONTROL_KINDS)


def test_validate_definition_rejects_schema_and_shape_errors() -> None:
    data = _definition_data()
    data["schema_version"] = 2

    with pytest.raises(MatrixDefinitionError, match="unsupported matrix definition schema_version"):
        validate_definition_data(data)

    with pytest.raises(MatrixDefinitionError, match="does not match the schema"):
        validate_definition_data({"schema_version": 1})


def _mutate_run_paths(case: str) -> Callable[[dict[str, Any]], None]:
    def _apply(data: dict[str, Any]) -> None:
        paths = data["run_paths"]
        if case == "no_paths":
            data["run_paths"] = []
        elif case == "blank_id":
            paths[0]["id"] = "  "
        elif case == "duplicate_id":
            paths.append(copy.deepcopy(paths[0]))
        elif case == "blank_description":
            paths[0]["description"] = " "
        elif case == "single_port":
            paths[0]["ports"] = ["agent_runtime"]
        elif case == "unknown_port":
            paths[0]["ports"].append("mystery_port")
        elif case == "repeated_port":
            paths[0]["ports"].append("agent_runtime")
        elif case == "uncovered_port":
            paths[1]["ports"] = [port for port in paths[1]["ports"] if port != "source_host"]
        else:
            raise AssertionError(case)

    return _apply


@pytest.mark.parametrize(
    ("case", "match"),
    [
        pytest.param("no_paths", "must declare at least one run path", id="no-paths"),
        pytest.param("blank_id", "run path id must not be blank", id="blank-id"),
        pytest.param("duplicate_id", "run path ids must be unique", id="duplicate-id"),
        pytest.param("blank_description", "must record a description", id="blank-description"),
        pytest.param("single_port", "must declare at least two interacting ports", id="single-port"),
        pytest.param("unknown_port", "names unknown port 'mystery_port'", id="unknown-port"),
        pytest.param("repeated_port", "repeats port 'agent_runtime'", id="repeated-port"),
        pytest.param("uncovered_port", "must cover every closed port; missing: source_host", id="uncovered-port"),
    ],
)
def test_validate_definition_rejects_bad_run_paths(case: str, match: str) -> None:
    data = _definition_data()
    _mutate_run_paths(case)(data)

    with pytest.raises(MatrixDefinitionError, match=match):
        validate_definition_data(data)


def _mutate_live_parity(case: str) -> Callable[[dict[str, Any]], None]:
    def _apply(data: dict[str, Any]) -> None:
        entries = data["live_parity"]
        if case == "empty":
            data["live_parity"] = []
        elif case == "blank_description":
            entries[0]["description"] = " "
        elif case == "unknown_seam":
            entries[0]["seam"] = "mystery"
        elif case == "low_risk_port":
            entries[0]["port"] = "tracker"
        elif case == "mismatched_seam_port":
            entries[0]["port"] = "model_endpoint"
        elif case == "duplicate_seam":
            entries.append(copy.deepcopy(entries[0]))
        elif case == "missing_seam":
            data["live_parity"] = [entry for entry in entries if entry["seam"] != "gateway"]
        elif case == "missing_binding":
            entries[-1].pop("binding", None)
        elif case == "unknown_binding":
            entries[-1]["binding"] = "mystery-binding"
        elif case == "duplicate_binding":
            entries[-1]["binding"] = entries[-2]["binding"]
        else:
            raise AssertionError(case)

    return _apply


@pytest.mark.parametrize(
    ("case", "match"),
    [
        pytest.param("empty", "must declare live parity checks", id="empty"),
        pytest.param("blank_description", "must record a description", id="blank-description"),
        pytest.param("unknown_seam", "is not a load-bearing seam", id="unknown-seam"),
        pytest.param("low_risk_port", "live parity is not allowed for low-risk port 'tracker'", id="low-risk-port"),
        pytest.param("mismatched_seam_port", "must use port 'agent_runtime'", id="mismatched-seam-port"),
        pytest.param("duplicate_seam", "declared more than once", id="duplicate-seam"),
        pytest.param("missing_seam", "missing: gateway", id="missing-seam"),
        pytest.param("missing_binding", "must name a binding", id="missing-binding"),
        pytest.param("unknown_binding", "is not a load-bearing second binding", id="unknown-binding"),
        pytest.param("duplicate_binding", "declared more than once", id="duplicate-binding"),
    ],
)
def test_validate_definition_rejects_bad_live_parity_claims(case: str, match: str) -> None:
    data = _definition_data()
    _mutate_live_parity(case)(data)

    with pytest.raises(MatrixDefinitionError, match=match):
        validate_definition_data(data)


def _mutate_negative_controls(case: str) -> Callable[[dict[str, Any]], None]:
    def _apply(data: dict[str, Any]) -> None:
        entries = data["negative_controls"]
        if case == "empty":
            data["negative_controls"] = []
        elif case == "blank_id":
            entries[0]["id"] = "  "
        elif case == "duplicate_id":
            entries.append(copy.deepcopy(entries[0]))
        elif case == "blank_description":
            entries[0]["description"] = " "
        elif case == "unknown_kind":
            entries[0]["kind"] = "mystery"
        elif case == "duplicate_kind":
            entries[1]["kind"] = entries[0]["kind"]
        elif case == "missing_kind":
            data["negative_controls"] = [entry for entry in entries if entry["kind"] != "redaction"]
        else:
            raise AssertionError(case)

    return _apply


@pytest.mark.parametrize(
    ("case", "match"),
    [
        ("empty", "must declare negative-control checks"),
        ("blank_id", "negative-control id must not be blank"),
        ("duplicate_id", "negative-control ids must be unique"),
        ("blank_description", "must record a description"),
        ("unknown_kind", "names unknown kind 'mystery'"),
        ("duplicate_kind", "declared more than once"),
        ("missing_kind", "missing: redaction"),
    ],
)
def test_validate_definition_rejects_bad_negative_controls(case: str, match: str) -> None:
    data = _definition_data()
    _mutate_negative_controls(case)(data)

    with pytest.raises(MatrixDefinitionError, match=match):
        validate_definition_data(data)


def test_load_definition_file_reads_valid_and_reports_io_and_yaml_errors(tmp_path: Path) -> None:
    copy_path = tmp_path / "matrix.yaml"
    copy_path.write_text(DEFINITION_PATH.read_text(encoding="utf-8"), encoding="utf-8")
    loaded = load_definition_file(copy_path)
    assert loaded == load_definition()

    with pytest.raises(MatrixDefinitionError, match="cannot read matrix definition"):
        load_definition_file(tmp_path / "missing.yaml")

    malformed = tmp_path / "malformed.yaml"
    malformed.write_text("schema_version: [", encoding="utf-8")
    with pytest.raises(MatrixDefinitionError, match="not valid YAML"):
        load_definition_file(malformed)


# ---------------------------------------------------------------------------
# Interaction pairs and pairwise covering array
# ---------------------------------------------------------------------------


def test_interacting_pairs_and_ports_follow_run_paths() -> None:
    definition = load_definition()
    pairs = interacting_pairs(definition)

    assert ("agent_runtime", "model_endpoint") in pairs
    assert ("tracker", "source_host") in pairs
    assert ("tracker", "policy_decision") not in pairs
    assert interacting_ports(definition) == tuple(port.value for port in Port)


def test_pairwise_covering_array_covers_every_interacting_pair_without_full_cross_product() -> None:
    definition = load_definition()
    ports = tuple(port.value for port in Port)
    pairs = interacting_pairs(definition)

    rows = pairwise_covering_array(ports, pairs)
    again = pairwise_covering_array(ports, pairs)

    assert rows == again
    assert not pairwise_coverage_gaps(definition, rows)
    assert len(rows) < len(LEVELS) ** len(ports)
    for row in rows:
        assert tuple(port for port, _level in row) == ports
        assert {level for _port, level in row} <= set(LEVELS)
    assert not pairwise_covering_array(ports, ())


def test_pairwise_coverage_gaps_reports_missing_combinations_for_partial_rows() -> None:
    definition = load_definition()

    gaps = pairwise_coverage_gaps(definition, [(("agent_runtime", ALTERNATE_LEVEL),)])

    assert gaps
    assert (("agent_runtime", ALTERNATE_LEVEL), ("model_endpoint", REFERENCE_LEVEL)) in gaps


def test_build_matrix_generates_base_swaps_pairwise_live_parity_and_negative_controls() -> None:
    definition = load_definition()
    manifest = _manifest()

    matrix = build_matrix(definition, manifest)

    base_cells = matrix.of_class("base")
    assert len(base_cells) == 1
    assert base_cells[0].id == manifest.ci_matrix.base_cell.id
    assert base_cells[0].stack == manifest.ci_matrix.base_cell.stack
    assert base_cells[0].packaging_shape == manifest.ci_matrix.base_cell.packaging_shape
    swap_cells = matrix.of_class("single_seam_swap")
    assert len(swap_cells) == len(Port)
    assert {cell.ports for cell in swap_cells} == {(port.value,) for port in Port}
    pairwise_cells = matrix.of_class("pairwise")
    assert pairwise_cells
    assert all(cell.assignment for cell in pairwise_cells)
    assert {(cell.ports, cell.seam, cell.binding) for cell in matrix.of_class("live_parity")} == {
        (("agent_runtime",), "runtime", None),
        (("model_endpoint",), "gateway", "direct-provider-endpoint"),
        (("model_endpoint",), "gateway", "external-gateway-endpoint"),
    }
    assert {cell.kind for cell in matrix.of_class("negative_control")} == set(REQUIRED_NEGATIVE_CONTROL_KINDS)
    ids = [cell.id for cell in matrix.cells]
    assert len(ids) == len(set(ids))
    assert {cell.cell_class for cell in matrix.cells} == set(CELL_CLASSES)


def test_meta_check_passes_on_the_generated_matrix() -> None:
    definition, manifest, matrix = _generated_matrix()

    problems = meta_check_problems(matrix, definition, manifest)

    assert not problems


# ---------------------------------------------------------------------------
# Meta-check negative controls
# ---------------------------------------------------------------------------


def _cells_without(matrix: CellMatrix, cell_id: str) -> tuple[MatrixCell, ...]:
    return tuple(cell for cell in matrix.cells if cell.id != cell_id)


def _append_cell(matrix: CellMatrix, cell: MatrixCell) -> tuple[MatrixCell, ...]:
    return (*matrix.cells, cell)


def _replace_cell(matrix: CellMatrix, cell_id: str, replacement: MatrixCell) -> tuple[MatrixCell, ...]:
    return tuple(replacement if cell.id == cell_id else cell for cell in matrix.cells)


@pytest.mark.parametrize(
    ("case", "match"),
    [
        ("missing", "exactly one base end-to-end cell, found 0"),
        ("duplicate", "exactly one base end-to-end cell, found 2"),
        ("wrong_id", "must match the version manifest base cell id"),
        ("wrong_stack", "must match the version manifest base cell stack"),
        ("wrong_packaging_shape", "must match the version manifest packaging shape"),
    ],
)
def test_meta_check_rejects_bad_base_cell(case: str, match: str) -> None:
    definition, manifest, matrix = _generated_matrix()
    base = matrix.of_class("base")[0]
    if case == "missing":
        cells = _cells_without(matrix, base.id)
    elif case == "duplicate":
        cells = _append_cell(matrix, base)
    elif case == "wrong_id":
        cells = _replace_cell(matrix, base.id, replace(base, id="other-base"))
    elif case == "wrong_stack":
        cells = _replace_cell(matrix, base.id, replace(base, stack="other-stack"))
    else:
        cells = _replace_cell(matrix, base.id, replace(base, packaging_shape="other-shape"))

    problems = meta_check_problems(_matrix_with(cells), definition, manifest)

    assert any(match in problem for problem in problems)


def test_meta_check_rejects_bad_swap_cells() -> None:
    definition, manifest, matrix = _generated_matrix()

    missing_tracker = meta_check_problems(_matrix_with(_cells_without(matrix, "swap-tracker")), definition, manifest)
    assert any("must contain a single-seam swap cell for port 'tracker'" in problem for problem in missing_tracker)

    zero_swap = replace(matrix.of_class("single_seam_swap")[0], ports=())
    zero_swap_problems = meta_check_problems(
        _matrix_with(_replace_cell(matrix, "swap-agent_runtime", zero_swap)),
        definition,
        manifest,
    )
    assert any("must swap exactly one port, swaps 0" in problem for problem in zero_swap_problems)

    double_swap = replace(matrix.of_class("single_seam_swap")[0], ports=("agent_runtime", "tracker"))
    two_port_problems = meta_check_problems(
        _matrix_with(_replace_cell(matrix, double_swap.id, double_swap)),
        definition,
        manifest,
    )
    assert any("must swap exactly one port, swaps 2" in problem for problem in two_port_problems)

    unknown_swap = replace(matrix.of_class("single_seam_swap")[0], ports=("mystery_port",))
    unknown_problems = meta_check_problems(
        _matrix_with(_replace_cell(matrix, unknown_swap.id, unknown_swap)),
        definition,
        manifest,
    )
    assert any("swaps unknown port 'mystery_port'" in problem for problem in unknown_problems)


def test_meta_check_rejects_missing_and_incomplete_pairwise_covering_array() -> None:
    definition, manifest, matrix = _generated_matrix()

    without_pairwise = [cell for cell in matrix.cells if cell.cell_class != "pairwise"]
    empty_problems = meta_check_problems(_matrix_with(tuple(without_pairwise)), definition, manifest)
    assert any("must contain a pairwise covering array" in problem for problem in empty_problems)

    partial_pairwise = replace(matrix.of_class("pairwise")[0], assignment=(("agent_runtime", ALTERNATE_LEVEL),))
    other_cells = [cell for cell in matrix.cells if cell.cell_class != "pairwise"]
    other_cells.append(partial_pairwise)
    gap_problems = meta_check_problems(_matrix_with(tuple(other_cells)), definition, manifest)
    assert any("pairwise covering array is missing combination" in problem for problem in gap_problems)


def test_meta_check_rejects_a_full_cross_product_job_set() -> None:
    definition, manifest, matrix = _generated_matrix()
    non_pairwise = [cell for cell in matrix.cells if cell.cell_class != "pairwise"]
    ports = tuple(port.value for port in Port)
    full_product_cells = [
        MatrixCell(
            id=f"full-{index:03d}",
            cell_class="pairwise",
            description="full cross-product row",
            ports=tuple(port for port, level in zip(ports, assignment, strict=True) if level == ALTERNATE_LEVEL),
            assignment=tuple(zip(ports, assignment, strict=True)),
        )
        for index, assignment in enumerate(product(LEVELS, repeat=len(ports)))
    ]

    problems = meta_check_problems(_matrix_with((*non_pairwise, *full_product_cells)), definition, manifest)

    assert any("full cross-product job set" in problem for problem in problems)
    assert any("full cross-product of the interacting ports" in problem for problem in problems)


def test_meta_check_rejects_a_full_cross_product_over_one_run_path() -> None:
    definition, manifest, matrix = _generated_matrix()
    non_pairwise = [cell for cell in matrix.cells if cell.cell_class != "pairwise"]
    ports = tuple(port.value for port in Port)
    governed_path = next(path for path in definition.run_paths if path.id == "governed-run")
    full_path_cells = []
    for index, combo in enumerate(product(LEVELS, repeat=len(governed_path.ports))):
        chosen = dict(zip(governed_path.ports, combo, strict=True))
        assignment = tuple((port, chosen.get(port, REFERENCE_LEVEL)) for port in ports)
        full_path_cells.append(
            MatrixCell(
                id=f"path-full-{index:02d}",
                cell_class="pairwise",
                description="full cross-product row for the governed run path",
                ports=tuple(port for port, level in assignment if level == ALTERNATE_LEVEL),
                assignment=assignment,
            )
        )

    problems = meta_check_problems(_matrix_with((*non_pairwise, *full_path_cells)), definition, manifest)

    assert any("full cross-product job set over the 'governed-run' run path" in problem for problem in problems)


def test_meta_check_allows_a_two_port_run_path_full_pairwise_product() -> None:
    data = _definition_data()
    data["run_paths"].append(
        {
            "id": "short-pair",
            "description": "Two interacting ports sharing one run path.",
            "ports": ["tracker", "source_host"],
        }
    )
    definition = validate_definition_data(data)
    manifest = _manifest()
    matrix = build_matrix(definition, manifest)

    problems = meta_check_problems(matrix, definition, manifest)

    assert not problems


def test_meta_check_rejects_unknown_cell_class_and_duplicate_ids() -> None:
    definition, manifest, matrix = _generated_matrix()

    unknown = MatrixCell(id="cross-product-cell", cell_class="cross_product", description="not a matrix cell class")
    class_problems = meta_check_problems(_matrix_with(_append_cell(matrix, unknown)), definition, manifest)
    assert any("has unknown cell class 'cross_product'" in problem for problem in class_problems)

    duplicate = matrix.of_class("base")[0]
    duplicate_problems = meta_check_problems(_matrix_with(_append_cell(matrix, duplicate)), definition, manifest)
    assert any("matrix cell id 'beta-reference-stack-base' is duplicated" in problem for problem in duplicate_problems)


def test_meta_check_rejects_bad_live_parity_cells() -> None:
    definition, manifest, matrix = _generated_matrix()

    missing_runtime = meta_check_problems(_matrix_with(_cells_without(matrix, "live-parity-runtime")), definition, manifest)
    assert any("live parity cell for the runtime seam" in problem for problem in missing_runtime)

    missing_gateway = meta_check_problems(
        _matrix_with(_cells_without(matrix, "live-parity-gateway-direct-provider-endpoint")),
        definition,
        manifest,
    )
    assert any("live parity cell for the gateway seam" in problem for problem in missing_gateway)

    runtime_cell = matrix.of_class("live_parity")[0]
    unknown_seam = replace(runtime_cell, seam="mystery")
    unknown_seam_problems = meta_check_problems(_matrix_with(_replace_cell(matrix, runtime_cell.id, unknown_seam)), definition, manifest)
    assert any("names unknown seam 'mystery'" in problem for problem in unknown_seam_problems)

    low_risk = replace(runtime_cell, ports=("tracker",), seam="runtime")
    low_risk_problems = meta_check_problems(_matrix_with(_replace_cell(matrix, runtime_cell.id, low_risk)), definition, manifest)
    assert any("live parity is not allowed for low-risk port 'tracker'" in problem for problem in low_risk_problems)

    mismatched = replace(runtime_cell, ports=("model_endpoint",), seam="runtime")
    mismatched_problems = meta_check_problems(_matrix_with(_replace_cell(matrix, runtime_cell.id, mismatched)), definition, manifest)
    assert any("must use port 'agent_runtime'" in problem for problem in mismatched_problems)

    multi_port = replace(runtime_cell, ports=("agent_runtime", "tracker"), seam="runtime")
    multi_port_problems = meta_check_problems(_matrix_with(_replace_cell(matrix, runtime_cell.id, multi_port)), definition, manifest)
    assert any("must use port 'agent_runtime'" in problem for problem in multi_port_problems)

    gateway_cell = next(cell for cell in matrix.of_class("live_parity") if cell.binding == "direct-provider-endpoint")
    unknown_binding = replace(gateway_cell, binding="mystery-binding")
    unknown_binding_problems = meta_check_problems(
        _matrix_with(_replace_cell(matrix, gateway_cell.id, unknown_binding)),
        definition,
        manifest,
    )
    assert any("names unknown binding 'mystery-binding'" in problem for problem in unknown_binding_problems)

    unnamed_binding = replace(gateway_cell, binding=None)
    unnamed_binding_problems = meta_check_problems(
        _matrix_with(_replace_cell(matrix, gateway_cell.id, unnamed_binding)),
        definition,
        manifest,
    )
    assert any("must name a binding" in problem for problem in unnamed_binding_problems)


def test_meta_check_does_not_require_cells_for_unbound_or_unknown_definition_entries() -> None:
    definition, manifest, matrix = _generated_matrix()
    unbound_gateway = LiveParityEntry(port="model_endpoint", seam="gateway", description="gateway without a binding")
    unknown_seam = LiveParityEntry(port="tracker", seam="mystery", description="unknown seam")
    base_entries = [entry for entry in definition.live_parity if entry.seam != "gateway"]
    modified = definition.model_copy(update={"live_parity": (*base_entries, unbound_gateway, unknown_seam)})

    problems = meta_check_problems(matrix, modified, manifest)

    assert not problems


def test_meta_check_rejects_bad_negative_control_cells() -> None:
    definition, manifest, matrix = _generated_matrix()

    missing_redaction = meta_check_problems(_matrix_with(_cells_without(matrix, "negative-control-redaction")), definition, manifest)
    assert any("negative-control cell of kind 'redaction'" in problem for problem in missing_redaction)

    redaction_cell = next(cell for cell in matrix.of_class("negative_control") if cell.id == "negative-control-redaction")
    unknown_kind = replace(redaction_cell, kind="mystery")
    unknown_problems = meta_check_problems(
        _matrix_with(_replace_cell(matrix, redaction_cell.id, unknown_kind)),
        definition,
        manifest,
    )
    assert any("names unknown kind 'mystery'" in problem for problem in unknown_problems)


def test_meta_check_reports_gaps_for_a_partial_pairwise_cell() -> None:
    """A pairwise cell that omits ports leaves pair combinations uncovered."""
    definition, manifest, matrix = _generated_matrix()
    base = matrix.of_class("base")[0]
    partial = MatrixCell(
        id="pairwise-partial",
        cell_class="pairwise",
        description="partial assignment",
        assignment=(("agent_runtime", ALTERNATE_LEVEL),),
    )

    problems = meta_check_problems(_matrix_with((base, partial)), definition, manifest)

    assert any("pairwise covering array is missing combination" in problem for problem in problems)
    assert any("must contain a single-seam swap cell for port" in problem for problem in problems)


# ---------------------------------------------------------------------------
# Rendering, drift check and CLI
# ---------------------------------------------------------------------------


def test_render_generated_block_contains_sections_and_escapes_cells() -> None:
    _definition, _manifest, matrix = _generated_matrix()
    base = matrix.of_class("base")[0]
    escaped = replace(base, stack="  ", packaging_shape="shape | pipe", description="line one\nline two \\ end")
    mutated = _matrix_with(_replace_cell(matrix, base.id, escaped))

    rendered = GENERATOR.render_generated_block(mutated)

    assert rendered.startswith(GENERATED_BEGIN)
    assert rendered.endswith(GENERATED_END)
    for heading in (
        "### Base end-to-end cell",
        "### Single-seam-swap cells",
        "### Pairwise covering array",
        "### Live parity checks",
        "### Negative-control checks",
    ):
        assert heading in rendered
    assert "| - | shape \\| pipe | line one line two \\\\ end |" in rendered


def test_render_generated_block_records_canonical_governance_envelope_diff_per_cell() -> None:
    _definition, _manifest, matrix = _generated_matrix()
    executions = execute_matrix_cells(matrix)
    base = next(record for record in executions if record.cell_class == "base")
    swap = next(record for record in executions if record.cell_id == "swap-tracker")
    tracker_index = tuple(port.value for port in Port).index(Port.TRACKER.value)
    mutated_envelope = replace(
        swap.governance_envelope,
        ports=tuple(replace(entry, envelope=replace(entry.envelope, schema="farna.governance-envelope/9.9")) if index == tracker_index else entry for index, entry in enumerate(swap.governance_envelope.ports)),
    )
    mutated_executions = [replace(swap, governance_envelope=mutated_envelope) if record.cell_id == "swap-tracker" else record for record in executions]

    rendered = GENERATOR.render_generated_block(matrix, executions=mutated_executions)

    assert "Canonical governance-envelope diff" in rendered
    assert f"empty (identical to {base.cell_id})" in rendered
    assert f"not empty: ports[{tracker_index}].envelope.schema: expected" in rendered

    swap_only = [record for record in mutated_executions if record.cell_class != "base"]
    no_base_rendered = GENERATOR.render_generated_block(matrix, executions=swap_only)
    assert "no base cell" in no_base_rendered


def test_extract_generated_block_reports_marker_errors() -> None:
    with pytest.raises(MatrixDefinitionError, match="expected exactly one"):
        GENERATOR.extract_generated_block("no markers here")
    with pytest.raises(MatrixDefinitionError, match="expected exactly one"):
        GENERATOR.extract_generated_block(f"{GENERATED_BEGIN}\n{GENERATED_BEGIN}\n{GENERATED_END}")
    with pytest.raises(MatrixDefinitionError, match="expected exactly one"):
        GENERATOR.extract_generated_block(f"{GENERATED_BEGIN}\n{GENERATED_END}\n{GENERATED_END}")
    with pytest.raises(MatrixDefinitionError, match="must appear after"):
        GENERATOR.extract_generated_block(f"{GENERATED_END}\n{GENERATED_BEGIN}")


def test_generated_block_problems_accepts_current_render_and_flags_hand_edit_and_missing_marker() -> None:
    _definition, _manifest, matrix = _generated_matrix()
    docs_text = "intro\n\n" + GENERATOR.render_generated_block(matrix) + "\n\noutro\n"

    assert not GENERATOR.generated_block_problems(docs_text, matrix)
    hand_edited = _hand_edit_cell_row(docs_text)
    problems = GENERATOR.generated_block_problems(hand_edited, matrix)
    assert len(problems) == 1
    assert "out of date with the matrix definition" in problems[0]

    marker_problems = GENERATOR.generated_block_problems("no generated block", matrix)
    assert len(marker_problems) == 1
    assert "expected exactly one" in marker_problems[0]


def test_apply_generated_block_replaces_only_the_block() -> None:
    _definition, _manifest, matrix = _generated_matrix()
    stale = f"intro\n\n{GENERATED_BEGIN}\nstale\n{GENERATED_END}\n\noutro\n"

    updated = GENERATOR.apply_generated_block(stale, matrix)
    again = GENERATOR.apply_generated_block(updated, matrix)

    assert updated.startswith("intro\n\n")
    assert updated.endswith("\n\noutro\n")
    assert "stale" not in updated
    assert again == updated


def test_load_generated_matrix_defaults_and_explicit_paths(tmp_path: Path) -> None:
    manifest_copy = tmp_path / "manifest.yaml"
    manifest_copy.write_text(MANIFEST_PATH.read_text(encoding="utf-8"), encoding="utf-8")
    definition_copy = tmp_path / "definition.yaml"
    definition_copy.write_text(DEFINITION_PATH.read_text(encoding="utf-8"), encoding="utf-8")

    default_definition, default_manifest, default_matrix = GENERATOR.load_generated_matrix()
    explicit_definition, explicit_manifest, explicit_matrix = GENERATOR.load_generated_matrix(manifest_copy, definition_copy)

    assert default_definition == explicit_definition
    assert default_manifest == explicit_manifest
    assert default_matrix == explicit_matrix


@pytest.mark.transport_allow_live_http
def test_generator_main_passes_on_real_tree_and_fails_on_hand_edit(tmp_path: Path) -> None:
    assert GENERATOR.main([]) == 0

    text = DOCS_PATH.read_text(encoding="utf-8")
    edited_path = tmp_path / "ci-cell-matrix.md"
    edited_path.write_text(_hand_edit_cell_row(text), encoding="utf-8")

    assert GENERATOR.main(["--docs", str(edited_path)]) == 1
    assert GENERATOR.main(["--write", "--docs", str(edited_path)]) == 0
    assert GENERATOR.main(["--docs", str(edited_path)]) == 0


@pytest.mark.transport_allow_live_http
def test_generator_main_reports_bad_inputs_and_unreadable_docs(tmp_path: Path) -> None:
    assert GENERATOR.main(["--docs", str(tmp_path / "missing.md")]) == 1
    assert GENERATOR.main(["--write", "--docs", str(tmp_path / "missing.md")]) == 1

    bad_docs = tmp_path / "bad.md"
    bad_docs.write_text("no markers", encoding="utf-8")
    assert GENERATOR.main(["--docs", str(bad_docs)]) == 1
    assert GENERATOR.main(["--write", "--docs", str(bad_docs)]) == 1

    bad_definition = tmp_path / "bad-definition.yaml"
    bad_definition.write_text("schema_version: 2\n", encoding="utf-8")
    assert GENERATOR.main(["--definition", str(bad_definition)]) == 1

    bad_manifest = tmp_path / "bad-manifest.yaml"
    bad_manifest.write_text("schema_version: 2\n", encoding="utf-8")
    assert GENERATOR.main(["--manifest", str(bad_manifest)]) == 1


def test_generator_check_document_reports_read_error(tmp_path: Path) -> None:
    _definition, _manifest, matrix = _generated_matrix()

    problems = GENERATOR.check_document(tmp_path / "missing.md", matrix)

    assert len(problems) == 1
    assert "cannot read" in problems[0]


def test_generator_write_document_reports_write_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _definition, _manifest, matrix = _generated_matrix()
    docs = tmp_path / "ci-cell-matrix.md"
    docs.write_text(GENERATOR.render_generated_block(matrix), encoding="utf-8")

    def _raise(self: Path, data: str, encoding: str | None = None) -> int:
        raise OSError("disk full")

    monkeypatch.setattr(Path, "write_text", _raise)

    problems = GENERATOR.write_document(docs, matrix)

    assert len(problems) == 1
    assert "cannot write" in problems[0]


@pytest.mark.transport_allow_live_http
def test_generator_main_reports_meta_check_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    definition, manifest, _matrix = _generated_matrix()

    def _broken_matrix(_manifest_path: Path | None = None, _definition_path: Path | None = None):
        return definition, manifest, CellMatrix(cells=())

    monkeypatch.setattr(GENERATOR, "load_generated_matrix", _broken_matrix)

    assert GENERATOR.main([]) == 1


@pytest.mark.transport_allow_live_http
def test_generator_main_reports_live_evidence_failure(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    def _fail(_definition: MatrixDefinition) -> Any:
        raise LiveParityError("live parity evidence is unavailable")

    monkeypatch.setattr(GENERATOR, "live_evidence_sources", _fail)

    assert GENERATOR.main([]) == 1
    assert "live parity evidence could not be produced" in capsys.readouterr().err


@pytest.mark.transport_allow_live_http
def test_generator_main_reports_cell_execution_failure(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    def _broken(_matrix: CellMatrix) -> tuple[None, list[str]]:
        return None, ["cell execution proof failed"]

    monkeypatch.setattr(GENERATOR, "_cell_execution_check_problems", _broken)

    assert GENERATOR.main([]) == 1
    assert "cell execution proof failed" in capsys.readouterr().err


def test_generator_reports_render_and_pipeline_definition_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    _definition, _manifest, matrix = _generated_matrix()

    def _render_failure(*_args: Any, **_kwargs: Any) -> str:
        raise CellExecutionError("render failed")

    monkeypatch.setattr(GENERATOR, "render_generated_block", _render_failure)
    render_problems = GENERATOR.generated_block_problems("docs", matrix)
    assert len(render_problems) == 1
    assert "cell execution render failed" in render_problems[0]
    monkeypatch.undo()

    def _definition_failure() -> Any:
        raise PipelineDefinitionError("definition failed")

    monkeypatch.setattr(GENERATOR, "load_pipeline_definition", _definition_failure)
    executions, execution_problems = GENERATOR._cell_execution_check_problems(matrix)
    assert executions is None
    assert len(execution_problems) == 1
    assert "cell execution failed" in execution_problems[0]


def test_generator_check_and_write_require_both_live_and_wire_results(tmp_path: Path) -> None:
    _definition, _manifest, matrix = _generated_matrix()
    docs = tmp_path / "ci-cell-matrix.md"
    docs.write_text(GENERATOR.render_generated_block(matrix), encoding="utf-8")

    check_problems = GENERATOR.check_document(docs, matrix, live_results=(), wire_results=None)
    assert check_problems == ["live parity evidence requires both live parity and captured-wire results"]
    write_problems = GENERATOR.write_document(docs, matrix, live_results=(), wire_results=None)
    assert write_problems == ["live parity evidence requires both live parity and captured-wire results"]
