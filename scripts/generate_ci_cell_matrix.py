#!/usr/bin/env python3
"""Generate and drift-check the CI cell matrix from its definition.

The matrix definition lives at ``backend/src/farna/ci_cell_matrix/matrix.yaml``
and the base end-to-end cell is named in the pinned version manifest at
``backend/src/farna/version_manifest/manifest.yaml``. The committed reference
pipeline definition at
``backend/src/farna/ci_cell_matrix/pipeline_definition.yaml`` is executed in the
base cell and in every single-seam-swap cell so the generated block records both
cells and the ARCH-05 execution proof. This script renders the generated cells
into the generated block in ``docs/ci-cell-matrix.md``.

Usage::

    python scripts/generate_ci_cell_matrix.py            # drift check
    python scripts/generate_ci_cell_matrix.py --write    # regenerate

The check exits 0 only when the generated matrix passes the meta-check and the
cell execution proof, and the committed generated block equals a fresh render of
the definition. A missing marker, a malformed definition or manifest, a
meta-check failure, a cell execution proof failure or a hand-edited cell fails
closed with exit 1.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
BACKEND_SRC = REPO_ROOT / "backend" / "src"
DOCS_PATH = REPO_ROOT / "docs" / "ci-cell-matrix.md"

if str(BACKEND_SRC) not in sys.path:
    sys.path.insert(0, str(BACKEND_SRC))

from farna.ci_cell_matrix import (
    CellMatrix,
    MatrixCell,
    MatrixDefinition,
    MatrixDefinitionError,
    build_matrix,
    load_definition,
    load_definition_file,
    meta_check_problems,
)
from farna.ci_cell_matrix.cell_execution import (
    CellExecutionError,
    CellExecutionRecord,
    PipelineDefinition,
    PipelineDefinitionError,
    canonical_governance_envelope_diff,
    cell_execution_problems,
    execute_matrix_cells,
    load_pipeline_definition,
)
from farna.ci_cell_matrix.live_parity import (
    CapturedWireResult,
    LiveParityError,
    LiveParityResult,
    execute_live_parity,
    extract_live_evidence_block,
    live_evidence_block_problems,
    low_risk_captured_wire_results,
    render_live_evidence_block,
)
from farna.version_manifest import VersionManifest, VersionManifestError, load_manifest, load_manifest_file

GENERATED_BEGIN = "<!-- ci-cell-matrix:begin -->"
GENERATED_END = "<!-- ci-cell-matrix:end -->"


def _cell(value: str | None, fallback: str = "-") -> str:
    if value is None or not value.strip():
        return fallback
    return value.replace("\\", "\\\\").replace("|", "\\|").replace("\n", " ").strip()


def _render_table(headers: Sequence[str], rows: Sequence[Sequence[str]]) -> list[str]:
    lines = ["| " + " | ".join(headers) + " |", "| " + " | ".join("---" for _ in headers) + " |"]
    lines.extend("| " + " | ".join(row) + " |" for row in rows)
    return lines


def _render_assignment(cell: MatrixCell) -> str:
    return "; ".join(f"{port}={level}" for port, level in cell.assignment)


def _render_base(matrix: CellMatrix) -> list[str]:
    rows = [
        [
            _cell(cell.id, "-"),
            _cell(cell.stack, "-"),
            _cell(cell.packaging_shape, "-"),
            _cell(cell.description, "-"),
        ]
        for cell in matrix.of_class("base")
    ]
    return ["### Base end-to-end cell", ""] + _render_table(["ID", "Stack", "Packaging shape", "Description"], rows)


def _render_swaps(matrix: CellMatrix) -> list[str]:
    rows = [
        [
            _cell(cell.id, "-"),
            _cell(", ".join(cell.ports), "-"),
            _cell(cell.description, "-"),
        ]
        for cell in matrix.of_class("single_seam_swap")
    ]
    return ["### Single-seam-swap cells", ""] + _render_table(["ID", "Swapped port", "Description"], rows)


def _render_envelope_diff(record: CellExecutionRecord, base: CellExecutionRecord | None) -> str:
    if record.cell_class == "base":
        return "baseline"
    if base is None:
        return "no base cell"
    diff = canonical_governance_envelope_diff(base.governance_envelope, record.governance_envelope)
    if not diff:
        return "empty (identical to " + base.cell_id + ")"
    return "not empty: " + "; ".join(diff)


def _render_cell_executions(executions: Sequence[CellExecutionRecord]) -> list[str]:
    base = next((record for record in executions if record.cell_class == "base"), None)
    rows = []
    for record in executions:
        if record.cell_class == "base":
            unchanged = "baseline"
        elif base is not None and record.pipeline_definition_digest == base.pipeline_definition_digest:
            unchanged = "yes (identical to " + base.cell_id + ")"
        else:
            unchanged = "no"
        rows.append(
            [
                _cell(record.cell_id, "-"),
                _cell(record.cell_class, "-"),
                _cell("; ".join(f"{port}={level}" for port, level in record.assignment), "-"),
                _cell(record.pipeline_definition_digest, "-"),
                _cell(record.governance_envelope_digest, "-"),
                _cell(_render_envelope_diff(record, base), "-"),
                _cell(unchanged, "-"),
            ],
        )
    return ["### Cell execution proof", ""] + _render_table(
        [
            "Cell ID",
            "Cell class",
            "Binding assignment",
            "Pipeline definition digest",
            "Governance-envelope digest",
            "Canonical governance-envelope diff",
            "Definition unchanged",
        ],
        rows,
    )


def _render_pairwise(matrix: CellMatrix) -> list[str]:
    rows = [
        [
            _cell(cell.id, "-"),
            _cell(", ".join(cell.ports), "-"),
            _cell(_render_assignment(cell), "-"),
        ]
        for cell in matrix.of_class("pairwise")
    ]
    return ["### Pairwise covering array", ""] + _render_table(["ID", "Alternate-binding ports", "Assignment"], rows)


def _render_live_parity(matrix: CellMatrix) -> list[str]:
    rows = [
        [
            _cell(cell.id, "-"),
            _cell(", ".join(cell.ports), "-"),
            _cell(cell.seam, "-"),
            _cell(cell.description, "-"),
        ]
        for cell in matrix.of_class("live_parity")
    ]
    return ["### Live parity checks", ""] + _render_table(["ID", "Port", "Seam", "Description"], rows)


def _render_negative_controls(matrix: CellMatrix) -> list[str]:
    rows = [
        [
            _cell(cell.id, "-"),
            _cell(cell.kind, "-"),
            _cell(cell.description, "-"),
        ]
        for cell in matrix.of_class("negative_control")
    ]
    return ["### Negative-control checks", ""] + _render_table(["ID", "Kind", "Description"], rows)


def _resolve_executions(
    matrix: CellMatrix,
    executions: Sequence[CellExecutionRecord] | None,
    pipeline_definition: PipelineDefinition | None,
) -> tuple[CellExecutionRecord, ...]:
    if executions is not None:
        return tuple(executions)
    return execute_matrix_cells(matrix, pipeline_definition)


def render_generated_block(
    matrix: CellMatrix,
    executions: Sequence[CellExecutionRecord] | None = None,
    pipeline_definition: PipelineDefinition | None = None,
) -> str:
    """Render the complete generated markdown block, markers included."""
    resolved_executions = _resolve_executions(matrix, executions, pipeline_definition)
    lines: list[str] = [GENERATED_BEGIN, ""]
    for renderer in (_render_base, _render_swaps):
        lines.extend(renderer(matrix))
        lines.append("")
    lines.extend(_render_cell_executions(resolved_executions))
    lines.append("")
    for renderer in (_render_pairwise, _render_live_parity, _render_negative_controls):
        lines.extend(renderer(matrix))
        lines.append("")
    lines.append(GENERATED_END)
    return "\n".join(lines)


def extract_generated_block(docs_text: str) -> str:
    """Return the text from the begin marker through the end marker inclusive."""
    begin_count = docs_text.count(GENERATED_BEGIN)
    end_count = docs_text.count(GENERATED_END)
    if begin_count != 1 or end_count != 1:
        raise MatrixDefinitionError(f"expected exactly one {GENERATED_BEGIN} and one {GENERATED_END} marker, found {begin_count} begin and {end_count} end")
    start = docs_text.index(GENERATED_BEGIN)
    end = docs_text.index(GENERATED_END)
    if end <= start:
        raise MatrixDefinitionError(f"{GENERATED_END} must appear after {GENERATED_BEGIN}")
    return docs_text[start : end + len(GENERATED_END)]


def generated_block_problems(
    docs_text: str,
    matrix: CellMatrix,
    executions: Sequence[CellExecutionRecord] | None = None,
    pipeline_definition: PipelineDefinition | None = None,
) -> list[str]:
    """Return drift problems for *docs_text* against *matrix*; empty means current."""
    try:
        current = extract_generated_block(docs_text)
    except MatrixDefinitionError as exc:
        return [str(exc)]
    try:
        expected = render_generated_block(matrix, executions, pipeline_definition)
    except (CellExecutionError, PipelineDefinitionError) as exc:
        return [f"cell execution render failed: {exc}"]
    if current != expected:
        return ["docs/ci-cell-matrix.md generated cells are out of date with the matrix definition; regenerate with `python scripts/generate_ci_cell_matrix.py --write`"]
    return []


def apply_generated_block(
    docs_text: str,
    matrix: CellMatrix,
    executions: Sequence[CellExecutionRecord] | None = None,
    pipeline_definition: PipelineDefinition | None = None,
) -> str:
    """Replace the generated block in *docs_text* with freshly rendered cells."""
    current = extract_generated_block(docs_text)
    return docs_text.replace(current, render_generated_block(matrix, executions, pipeline_definition), 1)


def check_document(
    docs_path: Path,
    matrix: CellMatrix,
    executions: Sequence[CellExecutionRecord] | None = None,
    pipeline_definition: PipelineDefinition | None = None,
    *,
    live_results: Sequence[LiveParityResult] | None = None,
    wire_results: Sequence[CapturedWireResult] | None = None,
) -> list[str]:
    """Return drift problems for *docs_path* against *matrix* and the live evidence."""
    try:
        docs_text = docs_path.read_text(encoding="utf-8")  # NOSONAR pythonsecurity:S8707
    except OSError as exc:
        return [f"cannot read {docs_path}: {exc}"]
    problems = generated_block_problems(docs_text, matrix, executions, pipeline_definition)
    if live_results is not None and wire_results is not None:
        problems.extend(live_evidence_block_problems(docs_text, live_results, wire_results))
    return problems


def apply_live_evidence_block(
    docs_text: str,
    live_results: Sequence[LiveParityResult],
    wire_results: Sequence[CapturedWireResult],
) -> str:
    """Replace the live parity evidence block in *docs_text* with a fresh render."""
    current = extract_live_evidence_block(docs_text)
    return docs_text.replace(current, render_live_evidence_block(live_results, wire_results), 1)


def write_document(
    docs_path: Path,
    matrix: CellMatrix,
    executions: Sequence[CellExecutionRecord] | None = None,
    pipeline_definition: PipelineDefinition | None = None,
    *,
    live_results: Sequence[LiveParityResult] | None = None,
    wire_results: Sequence[CapturedWireResult] | None = None,
) -> list[str]:
    """Rewrite the generated and live evidence blocks in *docs_path*; return problems on failure."""
    try:
        docs_text = docs_path.read_text(encoding="utf-8")  # NOSONAR pythonsecurity:S8707
    except OSError as exc:
        return [f"cannot read {docs_path}: {exc}"]
    try:
        updated = apply_generated_block(docs_text, matrix, executions, pipeline_definition)
        if live_results is not None and wire_results is not None:
            updated = apply_live_evidence_block(updated, live_results, wire_results)
    except (MatrixDefinitionError, CellExecutionError, PipelineDefinitionError, LiveParityError) as exc:
        return [str(exc)]
    try:
        docs_path.write_text(updated, encoding="utf-8")  # NOSONAR pythonsecurity:S8707
    except OSError as exc:
        return [f"cannot write {docs_path}: {exc}"]
    return []


def live_evidence_sources(definition: MatrixDefinition) -> tuple[tuple[LiveParityResult, ...], tuple[CapturedWireResult, ...]]:
    """Execute the recorded live parity workload and low-risk captured-wire replay."""
    return execute_live_parity(definition), low_risk_captured_wire_results()


def load_generated_matrix(
    manifest_path: Path | None = None,
    definition_path: Path | None = None,
) -> tuple[MatrixDefinition, VersionManifest, CellMatrix]:
    """Load the manifest, definition and generated matrix."""
    manifest = load_manifest() if manifest_path is None else load_manifest_file(manifest_path)
    definition = load_definition() if definition_path is None else load_definition_file(definition_path)
    return definition, manifest, build_matrix(definition, manifest)


def _cell_execution_check_problems(matrix: CellMatrix) -> tuple[tuple[CellExecutionRecord, ...] | None, list[str]]:
    try:
        pipeline_definition = load_pipeline_definition()
        executions = execute_matrix_cells(matrix, pipeline_definition)
    except (CellExecutionError, PipelineDefinitionError) as exc:
        return None, [f"cell execution failed: {exc}"]
    return executions, cell_execution_problems(executions, matrix, pipeline_definition)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Generate and drift-check the conformance CI cell matrix.")
    parser.add_argument("--write", action="store_true", help="Rewrite the generated cells in the docs page instead of checking them.")
    parser.add_argument("--manifest", type=Path, default=None, help="Version manifest path; defaults to the packaged manifest.")
    parser.add_argument("--definition", type=Path, default=None, help="Matrix definition path; defaults to the packaged definition.")
    parser.add_argument("--docs", type=Path, default=DOCS_PATH, help="Documentation page holding the generated block.")
    return parser


def _report_problems(problems: Sequence[str]) -> None:
    for problem in problems:
        print(f"FAILED: {problem}", file=sys.stderr)


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)

    try:
        definition, manifest, matrix = load_generated_matrix(args.manifest, args.definition)
    except (VersionManifestError, MatrixDefinitionError) as exc:
        print(f"FAILED: matrix inputs are invalid: {exc}", file=sys.stderr)
        return 1

    try:
        live_results, wire_results = live_evidence_sources(definition)
    except LiveParityError as exc:
        print(f"FAILED: live parity evidence could not be produced: {exc}", file=sys.stderr)
        return 1

    problems = meta_check_problems(
        matrix,
        definition,
        manifest,
        live_parity_results=live_results,
        captured_wire_results=wire_results,
    )
    if problems:
        _report_problems(problems)
        return 1

    executions, execution_problems = _cell_execution_check_problems(matrix)
    if execution_problems or executions is None:
        _report_problems(execution_problems)
        return 1

    if args.write:
        problems = write_document(
            args.docs,
            matrix,
            executions,
            live_results=live_results,
            wire_results=wire_results,
        )
        if problems:
            _report_problems(problems)
            return 1
        print(f"Regenerated CI cell matrix in {args.docs}", file=sys.stderr)
        return 0

    problems = check_document(
        args.docs,
        matrix,
        executions,
        live_results=live_results,
        wire_results=wire_results,
    )
    if problems:
        _report_problems(problems)
        return 1
    print("CI cell matrix is current", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
