#!/usr/bin/env python3
"""Generate and drift-check the CI cell matrix from its definition.

The matrix definition lives at ``backend/src/farna/ci_cell_matrix/matrix.yaml``
and the base end-to-end cell is named in the pinned version manifest at
``backend/src/farna/version_manifest/manifest.yaml``. This script renders the
generated cells into the generated block in ``docs/ci-cell-matrix.md``.

Usage::

    python scripts/generate_ci_cell_matrix.py            # drift check
    python scripts/generate_ci_cell_matrix.py --write    # regenerate

The check exits 0 only when the generated matrix passes the meta-check and the
committed generated block equals a fresh render of the definition. A missing
marker, a malformed definition or manifest, a meta-check failure or a hand-edited
cell fails closed with exit 1.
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


def render_generated_block(matrix: CellMatrix) -> str:
    """Render the complete generated markdown block, markers included."""
    lines: list[str] = [GENERATED_BEGIN, ""]
    for renderer in (_render_base, _render_swaps, _render_pairwise, _render_live_parity, _render_negative_controls):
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


def generated_block_problems(docs_text: str, matrix: CellMatrix) -> list[str]:
    """Return drift problems for *docs_text* against *matrix*; empty means current."""
    try:
        current = extract_generated_block(docs_text)
    except MatrixDefinitionError as exc:
        return [str(exc)]
    expected = render_generated_block(matrix)
    if current != expected:
        return ["docs/ci-cell-matrix.md generated cells are out of date with the matrix definition; regenerate with `python scripts/generate_ci_cell_matrix.py --write`"]
    return []


def apply_generated_block(docs_text: str, matrix: CellMatrix) -> str:
    """Replace the generated block in *docs_text* with freshly rendered cells."""
    current = extract_generated_block(docs_text)
    return docs_text.replace(current, render_generated_block(matrix), 1)


def check_document(docs_path: Path, matrix: CellMatrix) -> list[str]:
    """Return drift problems for *docs_path* against *matrix*."""
    # ``docs_path`` is the repo docs page or an operator-supplied CLI path
    # (--docs on this script), never user- or model-supplied, so this S8707
    # taint flow is a false positive: a caller that can name the path can
    # already read it.
    try:
        docs_text = docs_path.read_text(encoding="utf-8")  # NOSONAR pythonsecurity:S8707
    except OSError as exc:
        return [f"cannot read {docs_path}: {exc}"]
    return generated_block_problems(docs_text, matrix)


def write_document(docs_path: Path, matrix: CellMatrix) -> list[str]:
    """Rewrite the generated block in *docs_path*; return problems instead on failure."""
    try:
        docs_text = docs_path.read_text(encoding="utf-8")  # NOSONAR pythonsecurity:S8707
    except OSError as exc:
        return [f"cannot read {docs_path}: {exc}"]
    try:
        updated = apply_generated_block(docs_text, matrix)
    except MatrixDefinitionError as exc:
        return [str(exc)]
    try:
        docs_path.write_text(updated, encoding="utf-8")  # NOSONAR pythonsecurity:S8707
    except OSError as exc:
        return [f"cannot write {docs_path}: {exc}"]
    return []


def load_generated_matrix(
    manifest_path: Path | None = None,
    definition_path: Path | None = None,
) -> tuple[MatrixDefinition, VersionManifest, CellMatrix]:
    """Load the manifest, definition and generated matrix."""
    manifest = load_manifest() if manifest_path is None else load_manifest_file(manifest_path)
    definition = load_definition() if definition_path is None else load_definition_file(definition_path)
    return definition, manifest, build_matrix(definition, manifest)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate and drift-check the conformance CI cell matrix.")
    parser.add_argument("--write", action="store_true", help="Rewrite the generated cells in the docs page instead of checking them.")
    parser.add_argument("--manifest", type=Path, default=None, help="Version manifest path; defaults to the packaged manifest.")
    parser.add_argument("--definition", type=Path, default=None, help="Matrix definition path; defaults to the packaged definition.")
    parser.add_argument("--docs", type=Path, default=DOCS_PATH, help="Documentation page holding the generated block.")
    args = parser.parse_args(argv)

    try:
        definition, manifest, matrix = load_generated_matrix(args.manifest, args.definition)
    except (VersionManifestError, MatrixDefinitionError) as exc:
        print(f"FAILED: matrix inputs are invalid: {exc}", file=sys.stderr)
        return 1

    problems = meta_check_problems(matrix, definition, manifest)
    if problems:
        for problem in problems:
            print(f"FAILED: {problem}", file=sys.stderr)
        return 1

    if args.write:
        problems = write_document(args.docs, matrix)
        if problems:
            for problem in problems:
                print(f"FAILED: {problem}", file=sys.stderr)
            return 1
        print(f"Regenerated CI cell matrix in {args.docs}", file=sys.stderr)
        return 0

    problems = check_document(args.docs, matrix)
    if problems:
        for problem in problems:
            print(f"FAILED: {problem}", file=sys.stderr)
        return 1
    print("CI cell matrix is current", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
