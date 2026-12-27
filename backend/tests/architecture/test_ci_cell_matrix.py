"""Architecture guard: the CI cell matrix is generated, drift-checked and meta-checked.

The base end-to-end cell is named in the pinned version manifest at
``backend/src/farna/version_manifest/manifest.yaml`` and the matrix definition
lives at ``backend/src/farna/ci_cell_matrix/matrix.yaml``. The generated cells
in ``docs/ci-cell-matrix.md`` must equal a fresh render, a hand edit must fail
the drift check, and the meta-check must assert one base cell, a single-seam
swap cell for every closed port, a pairwise covering array for the interacting
ports, live parity cells for the runtime and gateway seams, every required
negative-control kind, and no full cross-product job set. The cell execution
proof asserts that the base cell and every single-seam-swap cell run the
identical committed pipeline definition unchanged with an empty governance-
envelope diff, and that the generated matrix output records both cells.
"""

from __future__ import annotations

import copy
import importlib.util
import sys
from dataclasses import replace
from itertools import product
from pathlib import Path

import pytest
import yaml

from farna.ci_cell_matrix import (
    ALTERNATE_LEVEL,
    CELL_CLASSES,
    LEVELS,
    LIVE_PARITY_SEAMS,
    REQUIRED_NEGATIVE_CONTROL_KINDS,
    CellMatrix,
    MatrixCell,
    interacting_pairs,
    pairwise_coverage_gaps,
)
from farna.ci_cell_matrix.cell_execution import (
    cell_execution_problems,
    execute_cell,
    execute_matrix_cells,
    load_pipeline_definition,
    validate_pipeline_definition_data,
)
from farna.ci_cell_matrix.live_parity import (
    LIVE_PARITY_EVIDENCE_BEGIN,
    LIVE_PARITY_EVIDENCE_END,
    captured_wire_result_problems,
    live_evidence_block_problems,
    live_parity_evidence_problems,
    live_parity_problems,
)
from farna.core.capability_manifest import Port

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
_DOCS = _REPO_ROOT / "docs" / "ci-cell-matrix.md"
_GENERATOR_PATH = _REPO_ROOT / "scripts" / "generate_ci_cell_matrix.py"
_PIPELINE_DEFINITION_PATH = _REPO_ROOT / "backend" / "src" / "farna" / "ci_cell_matrix" / "pipeline_definition.yaml"


def _load_generator():
    spec = importlib.util.spec_from_file_location("generate_ci_cell_matrix_architecture_under_test", _GENERATOR_PATH)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {_GENERATOR_PATH}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


GENERATOR = _load_generator()


@pytest.fixture(scope="module")
def generator_evidence():
    definition, manifest, matrix = GENERATOR.load_generated_matrix()
    live_results, wire_results = GENERATOR.live_evidence_sources(definition)
    return definition, manifest, matrix, live_results, wire_results


def test_generated_matrix_matches_the_definition() -> None:
    _definition, _manifest, matrix = GENERATOR.load_generated_matrix()
    docs_text = _DOCS.read_text(encoding="utf-8")

    problems = GENERATOR.generated_block_problems(docs_text, matrix)

    assert not problems, "\n".join(problems)


def _hand_edit_cell_row(text: str) -> str:
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if line.startswith("| swap-source_host |"):
            edited = line.replace(" | source_host |", " | edited_port |")
            assert edited != line, "the swap-source_host row no longer contains its port cell"
            lines[index] = edited
            suffix = "\n" if text.endswith("\n") else ""
            return "\n".join(lines) + suffix
    raise AssertionError("generated cells do not contain the swap-source_host row")


def test_hand_edited_generated_matrix_fails_the_drift_check(tmp_path: Path) -> None:
    _definition, _manifest, matrix = GENERATOR.load_generated_matrix()
    docs_text = _DOCS.read_text(encoding="utf-8")
    edited_path = tmp_path / "ci-cell-matrix.md"
    edited_path.write_text(_hand_edit_cell_row(docs_text), encoding="utf-8")

    problems = GENERATOR.generated_block_problems(edited_path.read_text(encoding="utf-8"), matrix)

    assert problems, "a hand-edited generated matrix must fail the drift check"


def test_meta_check_asserts_base_swaps_pairwise_live_parity_negative_controls_and_no_cross_product() -> None:
    definition, manifest, matrix = GENERATOR.load_generated_matrix()

    problems = GENERATOR.meta_check_problems(matrix, definition, manifest)

    assert not problems, "\n".join(problems)

    base_cells = matrix.of_class("base")
    assert len(base_cells) == 1
    assert base_cells[0].id == manifest.ci_matrix.base_cell.id
    swap_cells = matrix.of_class("single_seam_swap")
    for port in Port:
        assert any(cell.ports == (port.value,) for cell in swap_cells), f"missing single-seam swap cell for {port.value}"
    pairwise_cells = matrix.of_class("pairwise")
    assert pairwise_cells
    assert not pairwise_coverage_gaps(definition, [cell.assignment for cell in pairwise_cells])
    full_product_size = len(LEVELS) ** len(Port)
    assert len(pairwise_cells) < full_product_size
    assert interacting_pairs(definition)
    binding_assignments = {cell.assignment for cell in pairwise_cells}
    binding_assignments.add(base_cells[0].assignment)
    assert len(binding_assignments) < full_product_size
    live_cells = matrix.of_class("live_parity")
    assert {(cell.ports, cell.seam) for cell in live_cells} == {
        (("agent_runtime",), "runtime"),
        (("model_endpoint",), "gateway"),
    }
    assert {cell.seam for cell in live_cells} == set(LIVE_PARITY_SEAMS)
    assert {cell.kind for cell in matrix.of_class("negative_control")} == set(REQUIRED_NEGATIVE_CONTROL_KINDS)
    assert {cell.cell_class for cell in matrix.cells} <= set(CELL_CLASSES)


def test_meta_check_negative_controls_reject_a_missing_swap_a_missing_pairwise_array_and_a_full_cross_product() -> None:
    definition, manifest, matrix = GENERATOR.load_generated_matrix()

    without_swap = CellMatrix(cells=tuple(cell for cell in matrix.cells if cell.id != "swap-tracker"))
    swap_problems = GENERATOR.meta_check_problems(without_swap, definition, manifest)
    assert any("single-seam swap cell for port 'tracker'" in problem for problem in swap_problems)

    without_pairwise = CellMatrix(cells=tuple(cell for cell in matrix.cells if cell.cell_class != "pairwise"))
    pairwise_problems = GENERATOR.meta_check_problems(without_pairwise, definition, manifest)
    assert any("must contain a pairwise covering array" in problem for problem in pairwise_problems)

    ports = tuple(port.value for port in Port)
    other_cells = [cell for cell in matrix.cells if cell.cell_class != "pairwise"]
    full_product_cells = [
        MatrixCell(
            id=f"cross-{index:03d}",
            cell_class="pairwise",
            description="full cross-product row",
            ports=tuple(port for port, level in zip(ports, assignment, strict=True) if level == ALTERNATE_LEVEL),
            assignment=tuple(zip(ports, assignment, strict=True)),
        )
        for index, assignment in enumerate(product(LEVELS, repeat=len(ports)))
    ]
    cross_product_problems = GENERATOR.meta_check_problems(
        CellMatrix(cells=(*other_cells, *full_product_cells)),
        definition,
        manifest,
    )
    assert any("full cross-product job set" in problem for problem in cross_product_problems)


def _execution_row(text: str, cell_id: str) -> str:
    prefix = f"| {cell_id} |"
    for line in text.splitlines():
        if line.startswith(prefix) and "sha256:" in line:
            return line
    raise AssertionError(f"generated execution proof has no row for cell {cell_id}")


def test_every_port_has_a_swap_cell_that_runs_the_identical_definition_unchanged() -> None:
    _definition, _manifest, matrix = GENERATOR.load_generated_matrix()
    pipeline_definition = load_pipeline_definition()
    records = execute_matrix_cells(matrix, pipeline_definition)
    docs_text = _DOCS.read_text(encoding="utf-8")

    problems = cell_execution_problems(records, matrix, pipeline_definition)
    assert not problems, "\n".join(problems)

    base_records = [record for record in records if record.cell_class == "base"]
    assert len(base_records) == 1
    base = base_records[0]
    assert base.cell_id == matrix.of_class("base")[0].id
    assert base.pipeline_definition_digest == pipeline_definition.digest
    assert "### Cell execution proof" in docs_text
    base_row = _execution_row(docs_text, base.cell_id)
    assert base.pipeline_definition_digest in base_row
    assert base.governance_envelope_digest in base_row

    for port in Port:
        swap_cell = next(cell for cell in matrix.of_class("single_seam_swap") if cell.ports == (port.value,))
        swap_record = next(record for record in records if record.cell_id == swap_cell.id)
        assert swap_record.pipeline_definition_digest == base.pipeline_definition_digest
        assert swap_record.governance_envelope_digest == base.governance_envelope_digest
        swap_row = _execution_row(docs_text, swap_cell.id)
        assert base.pipeline_definition_digest in swap_row
        assert base.governance_envelope_digest in swap_row
        assert f"yes (identical to {base.cell_id})" in swap_row
        assert f"empty (identical to {base.cell_id})" in swap_row
        assert "Canonical governance-envelope diff" in docs_text
        assert f"{port.value}=alternate" in swap_row
        assert len(dict(swap_record.bindings)) == len(Port)


def test_changed_pipeline_definition_fails_the_binding_swap_proof() -> None:
    _definition, _manifest, matrix = GENERATOR.load_generated_matrix()
    pipeline_definition = load_pipeline_definition()
    records = list(execute_matrix_cells(matrix, pipeline_definition))
    data = yaml.safe_load(_PIPELINE_DEFINITION_PATH.read_text(encoding="utf-8"))
    mutated_data = copy.deepcopy(data)
    mutated_data["nodes"][-1]["capability"] = "ticket.write"
    changed_definition = validate_pipeline_definition_data(mutated_data)
    assert changed_definition.digest != pipeline_definition.digest

    changed_cell = next(cell for cell in matrix.of_class("single_seam_swap") if cell.ports == ("tracker",))
    changed_record = execute_cell(changed_cell, changed_definition)
    mutated_records = [changed_record if record.cell_id == changed_cell.id else record for record in records]
    problems = cell_execution_problems(mutated_records, matrix, pipeline_definition)

    assert any("ran a changed pipeline definition" in problem for problem in problems)
    assert any(changed_definition.digest in problem for problem in problems)


def test_hand_edited_execution_digest_fails_the_drift_check(tmp_path: Path) -> None:
    _definition, _manifest, matrix = GENERATOR.load_generated_matrix()
    docs_text = _DOCS.read_text(encoding="utf-8")
    lines = docs_text.splitlines()
    for index, line in enumerate(lines):
        if line.startswith("| swap-source_host |") and "sha256:" in line:
            edited = line.replace("sha256:", "sha256:0", 1)
            assert edited != line, "the swap-source_host execution row no longer contains a digest"
            lines[index] = edited
            break
    else:
        raise AssertionError("generated execution proof has no swap-source_host row")
    edited_path = tmp_path / "ci-cell-matrix.md"
    edited_path.write_text("\n".join(lines) + ("\n" if docs_text.endswith("\n") else ""), encoding="utf-8")

    problems = GENERATOR.generated_block_problems(edited_path.read_text(encoding="utf-8"), matrix)

    assert problems, "a hand-edited execution digest must fail the drift check"


def test_live_parity_and_captured_wire_evidence_matches_the_recorded_docs(generator_evidence) -> None:
    definition, manifest, matrix, live_results, wire_results = generator_evidence
    docs_text = _DOCS.read_text(encoding="utf-8")

    evidence_problems = live_parity_evidence_problems(live_results, wire_results, definition)
    block_problems = live_evidence_block_problems(docs_text, live_results, wire_results)
    meta_problems = GENERATOR.meta_check_problems(
        matrix,
        definition,
        manifest,
        live_parity_results=live_results,
        captured_wire_results=wire_results,
    )

    assert not evidence_problems, "\n".join(evidence_problems)
    assert not block_problems, "\n".join(block_problems)
    assert not meta_problems, "\n".join(meta_problems)
    assert {result.seam for result in live_results} == {"runtime", "gateway"}
    assert all(result.parity_matched for result in live_results)
    assert all(result.conformance_kit_passed for result in live_results)
    assert all(result.live_executed for result in live_results)
    assert {result.port for result in wire_results} == {"rules_projection", "tracker", "source_host"}
    assert all(not result.live_parity_claimed for result in wire_results)


def test_matrix_live_parity_evidence_check_rejects_a_low_risk_claim(generator_evidence) -> None:
    definition, manifest, matrix, live_results, wire_results = generator_evidence
    live_results = list(live_results)
    wire_results = list(wire_results)
    runtime_result = next(result for result in live_results if result.seam == "runtime")
    low_risk_claim = replace(runtime_result, port="tracker")
    claimed_live_results = [low_risk_claim if result is runtime_result else result for result in live_results]
    live_problems = live_parity_problems(claimed_live_results, definition)
    meta_problems = GENERATOR.meta_check_problems(
        matrix,
        definition,
        manifest,
        live_parity_results=claimed_live_results,
    )
    tracker_wire = next(result for result in wire_results if result.binding == "linear")
    wire_claim = replace(tracker_wire, live_parity_claimed=True)
    claimed_wire_results = [wire_claim if result is tracker_wire else result for result in wire_results]
    wire_problems = captured_wire_result_problems(claimed_wire_results)
    wire_meta_problems = GENERATOR.meta_check_problems(
        matrix,
        definition,
        manifest,
        captured_wire_results=claimed_wire_results,
    )

    assert any("live parity is not allowed for low-risk port 'tracker'" in problem for problem in live_problems)
    assert any("live parity is not allowed for low-risk port 'tracker'" in problem for problem in meta_problems)
    assert any("live parity is not allowed for low-risk port 'tracker'" in problem for problem in wire_problems)
    assert any("live parity is not allowed for low-risk port 'tracker'" in problem for problem in wire_meta_problems)


def test_hand_edited_live_evidence_block_fails_the_drift_check(generator_evidence) -> None:
    _definition, _manifest, _matrix, live_results, wire_results = generator_evidence
    docs_text = _DOCS.read_text(encoding="utf-8")
    begin = docs_text.index(LIVE_PARITY_EVIDENCE_BEGIN)
    end = docs_text.index(LIVE_PARITY_EVIDENCE_END) + len(LIVE_PARITY_EVIDENCE_END)
    edited_block = docs_text[begin:end].replace(" | matched | ", " | drifted | ", 1)
    assert edited_block != docs_text[begin:end], "generated live evidence block no longer contains a matched parity row"
    edited_docs = docs_text[:begin] + edited_block + docs_text[end:]
    assert " | drifted | " in edited_docs

    problems = live_evidence_block_problems(edited_docs, live_results, wire_results)

    assert any("live parity and captured-wire evidence block is out of date" in problem for problem in problems)


def test_generator_main_checks_live_evidence_and_rejects_low_risk_claims(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str], generator_evidence) -> None:
    _definition, _manifest, _matrix, live_results, wire_results = generator_evidence
    monkeypatch.setattr(GENERATOR, "live_evidence_sources", lambda _definition: (tuple(live_results), tuple(wire_results)))
    assert GENERATOR.main([]) == 0
    capsys.readouterr()

    docs_text = _DOCS.read_text(encoding="utf-8")
    edited_block = docs_text.replace(" | matched | ", " | drifted | ", 1)
    edited_docs = tmp_path / "edited-live-evidence.md"
    edited_docs.write_text(edited_block, encoding="utf-8")
    assert GENERATOR.main(["--docs", str(edited_docs)]) == 1
    assert "out of date" in capsys.readouterr().err

    runtime_result = next(result for result in live_results if result.seam == "runtime")
    claimed_live = [replace(runtime_result, port="tracker") if result is runtime_result else result for result in live_results]
    monkeypatch.setattr(GENERATOR, "live_evidence_sources", lambda _definition: (tuple(claimed_live), tuple(wire_results)))
    assert GENERATOR.main([]) == 1
    assert "live parity is not allowed for low-risk port 'tracker'" in capsys.readouterr().err

    rewritten = tmp_path / "rewritten-live-evidence.md"
    rewritten.write_text(edited_block, encoding="utf-8")
    monkeypatch.setattr(GENERATOR, "live_evidence_sources", lambda _definition: (tuple(live_results), tuple(wire_results)))
    assert GENERATOR.main(["--write", "--docs", str(rewritten)]) == 0
    capsys.readouterr()
    assert GENERATOR.main(["--docs", str(rewritten)]) == 0
