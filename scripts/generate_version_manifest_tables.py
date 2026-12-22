#!/usr/bin/env python3
"""Generate and drift-check the tables derived from the pinned version manifest.

The manifest lives at ``backend/src/farna/version_manifest/manifest.yaml``. This
script renders the reference-stack, supported-stack, supported-stack tuple,
component, Beta proof binding, capability, proof-cell and CI cell matrix
base-cell tables into the generated block in ``docs/version-manifest.md``. The
reference-stack rows join the version manifest's declared per-port bindings
with each port's adapter capability manifest.

Usage::

    python scripts/generate_version_manifest_tables.py            # drift check
    python scripts/generate_version_manifest_tables.py --write    # regenerate

The check exits 0 only when the committed generated block equals a fresh render
of the manifest. A missing marker, a malformed manifest or a hand-edited table
fails closed with exit 1.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
BACKEND_SRC = REPO_ROOT / "backend" / "src"
DOCS_PATH = REPO_ROOT / "docs" / "version-manifest.md"

if str(BACKEND_SRC) not in sys.path:
    sys.path.insert(0, str(BACKEND_SRC))

from farna.reference_stack import install_reference_stack
from farna.version_manifest import (
    TUPLE_VERSION_KEYS,
    ProofCell,
    StackTuple,
    VersionManifest,
    VersionManifestError,
    load_manifest,
    load_manifest_file,
)

GENERATED_BEGIN = "<!-- version-manifest:begin -->"
GENERATED_END = "<!-- version-manifest:end -->"
NOT_RECORDED = "not recorded"
SUPPORT_WINDOW_HEADER = "Support window"
PROOF_CELL_HEADER = "Proof cell"
CONTRACT_VERSION_HEADER = "Contract version"


def _cell(value: str | None, fallback: str) -> str:
    if value is None or not value.strip():
        return fallback
    return value.replace("\\", "\\\\").replace("|", "\\|").replace("\n", " ").strip()


def _detail(parts: Sequence[str | None]) -> str:
    kept = [part.strip() for part in parts if part is not None and part.strip()]
    return "; ".join(kept) if kept else "-"


def _render_table(headers: Sequence[str], rows: Sequence[Sequence[str]]) -> list[str]:
    lines = ["| " + " | ".join(headers) + " |", "| " + " | ".join("---" for _ in headers) + " |"]
    lines.extend("| " + " | ".join(row) + " |" for row in rows)
    return lines


def supported_stack_rows(manifest: VersionManifest) -> tuple[tuple[StackTuple, ProofCell], ...]:
    """Return ``(stack, proof_cell)`` rows for supported stacks with a passing proof cell.

    A stack marked ``supported`` without a declared passing proof cell for that
    same stack is an inconsistent claim and fails generation with a named error.
    """
    proofs = {cell.id: cell for cell in manifest.proof_cells}
    rows: list[tuple[StackTuple, ProofCell]] = []
    for stack in manifest.supported_stacks:
        if stack.status != "supported":
            continue
        proof = proofs.get(stack.proof_cell or "")
        if proof is None or proof.status != "passed" or proof.stack != stack.id:
            raise VersionManifestError(f"supported stack {stack.id!r} has no passing proof cell and must not be listed as supported")
        rows.append((stack, proof))
    return tuple(rows)


def _render_reference_stack(manifest: VersionManifest) -> list[str]:
    installation = install_reference_stack(manifest)
    lines = [
        "### Reference stack bindings",
        "",
        f"The `{installation.id}` reference stack (version `{installation.version}`) binds every closed port to its default adapter for stack tuple `{installation.stack_tuple}`. Generated from the version manifest, each port's adapter capability manifest and the executed conformance kit result for its contract-reference binding.",
        "",
    ]
    rows = [
        [
            _cell(installation.name, installation.id),
            _cell(installation.version, "-"),
            _cell(installation.stack_tuple, "-"),
            _cell(binding.port, "-"),
            _cell(binding.adapter, "-"),
            _cell(binding.adapter_version, "-"),
            _cell(binding.contract_version, "-"),
            _cell(binding.manifest_digest, "-"),
            _cell(", ".join(binding.required_capabilities), "-"),
            _cell(", ".join(binding.optional_capabilities), "-"),
            _cell(binding.conformance_proof, "no conformance proof"),
        ]
        for binding in installation.bindings
    ]
    return lines + _render_table(
        [
            "Reference stack",
            "Version",
            "Stack tuple",
            "Port",
            "Adapter",
            "Adapter version",
            CONTRACT_VERSION_HEADER,
            "Manifest digest",
            "Required capabilities",
            "Optional capabilities",
            "Proof",
        ],
        rows,
    )


def _render_supported_stacks(manifest: VersionManifest) -> list[str]:
    supported = supported_stack_rows(manifest)
    lines = ["### Supported stack tuples", ""]
    if not supported:
        lines.append("No supported stack tuples are claimed yet. A tuple is listed here only when the manifest records exact versions for every tuple tool, a support window, the repository probe outcome, the declined outcome and a passing proof cell.")
        return lines
    rows = [
        [
            _cell(stack.name, stack.id),
            _cell(stack.id, "-"),
            stack.milestone,
            _cell(stack.support_window, "missing"),
            _cell(stack.repository_probe, "missing"),
            _cell(stack.declined_outcome, "missing"),
            _cell(proof.id, "missing"),
        ]
        for stack, proof in supported
    ]
    return lines + _render_table(
        ["Stack", "ID", "Milestone", SUPPORT_WINDOW_HEADER, "Repository probe", "Declined outcome", PROOF_CELL_HEADER],
        rows,
    )


def _render_supported_tuple_table(manifest: VersionManifest) -> list[str]:
    supported = supported_stack_rows(manifest)
    lines = ["### Supported-stack tuple versions", ""]
    if not supported:
        lines.append("No supported-stack tuple versions are recorded yet. A tuple is listed here only with exact versions for language, toolchain, package manager, test and lint, a support window and a passing proof cell; a tuple missing any of those fails generation.")
        return lines
    rows: list[list[str]] = []
    for stack, proof in supported:
        missing = [key for key in TUPLE_VERSION_KEYS if not (stack.versions.get(key) or "").strip()]
        if missing:
            raise VersionManifestError(f"supported stack {stack.id!r} is missing exact version(s) for: {', '.join(missing)}")
        if stack.support_window is None or not stack.support_window.strip():
            raise VersionManifestError(f"supported stack {stack.id!r} must record a support window")
        rows.append(
            [
                _cell(stack.name, stack.id),
                _cell(stack.id, "-"),
                _cell(stack.versions.get("language"), "missing"),
                _cell(stack.versions.get("toolchain"), "missing"),
                _cell(stack.versions.get("package_manager"), "missing"),
                _cell(stack.versions.get("test"), "missing"),
                _cell(stack.versions.get("lint"), "missing"),
                _cell(stack.support_window, "missing"),
                _cell(proof.id, "missing"),
            ]
        )
    return lines + _render_table(
        ["Stack", "ID", "Language", "Toolchain", "Package manager", "Test", "Lint", SUPPORT_WINDOW_HEADER, PROOF_CELL_HEADER],
        rows,
    )


def _render_proof_cells(manifest: VersionManifest) -> list[str]:
    lines = ["### Proof cells", ""]
    if not manifest.proof_cells:
        lines.append("No proof cells are declared yet.")
        return lines
    rows = [
        [
            _cell(cell.id, "-"),
            _cell(cell.kind, "-"),
            _cell(cell.stack, "-"),
            _cell(cell.status, "-"),
            _cell(cell.evidence, "not recorded"),
            _cell(cell.note, "-"),
        ]
        for cell in manifest.proof_cells
    ]
    return lines + _render_table([PROOF_CELL_HEADER, "Kind", "Stack", "Status", "Evidence", "Note"], rows)


def _render_declared_stacks(stacks: Sequence[StackTuple]) -> list[str]:
    declared = [stack for stack in stacks if stack.status != "supported"]
    lines = ["### Declared stack tuples not yet supported", ""]
    if not declared:
        lines.append("Every declared stack tuple is supported.")
        return lines
    rows = [
        [
            _cell(stack.name, stack.id),
            _cell(stack.id, "-"),
            stack.milestone,
            _cell(stack.status, "-"),
            _cell(stack.versions.get("language"), "pending"),
            _cell(stack.versions.get("toolchain"), "pending"),
            _cell(stack.versions.get("package_manager"), "pending"),
            _cell(stack.versions.get("test"), "pending"),
            _cell(stack.versions.get("lint"), "pending"),
            _cell(stack.support_window, "pending"),
            _cell(stack.repository_probe, "pending"),
            _cell(stack.declined_outcome, "pending"),
            _cell(stack.proof_cell, "pending"),
            _cell(stack.pending_reason, "-"),
        ]
        for stack in declared
    ]
    return lines + _render_table(
        ["Stack", "ID", "Milestone", "Status", "Language", "Toolchain", "Package manager", "Test", "Lint", SUPPORT_WINDOW_HEADER, "Repository probe", "Declined outcome", PROOF_CELL_HEADER, "Reason not supported"],
        rows,
    )


def _render_components(manifest: VersionManifest) -> list[str]:
    lines = ["### Component inventory", ""]
    rows: list[list[str]] = []
    for component in manifest.components:
        detail = _detail([component.pin_source, component.note, component.pending_reason])
        if component.version is not None and component.version.strip():
            version_text = component.version
        elif component.version_source is not None and component.version_source.strip():
            version_text = f"source: {component.version_source}"
        else:
            version_text = NOT_RECORDED
        rows.append(
            [
                _cell(component.name, component.id),
                _cell(component.id, "-"),
                _cell(version_text, NOT_RECORDED),
                _cell(component.digest, "not pinned"),
                _cell(component.licence, NOT_RECORDED),
                _cell(component.status, "-"),
                _cell(detail, "-"),
            ]
        )
    router = manifest.farna_router
    router_licence = f"{router.wrapped_gateway_licence} (wrapped gateway); {router.wrapper_licence} (wrapper)"
    rows.append(
        [
            _cell(router.name, router.id),
            _cell(router.id, "-"),
            _cell(router.version, NOT_RECORDED),
            _cell(router.digest, "not pinned"),
            _cell(router_licence, NOT_RECORDED),
            _cell(router.status, "-"),
            _cell(_detail([router.pin_source, router.note, router.pending_reason]), "-"),
        ]
    )
    return lines + _render_table(["Component", "ID", "Version", "Digest", "Licence", "Status", "Pin source / pending reason"], rows)


def _render_bindings(manifest: VersionManifest) -> list[str]:
    lines = ["### Beta proof bindings", ""]
    if not manifest.bindings:
        lines.append("No Beta proof bindings are declared yet.")
        return lines
    rows = [
        [
            _cell(binding.role, "-"),
            _cell(binding.port, "-"),
            _cell(binding.adapter, "-"),
            _cell(binding.contract_version, "-"),
        ]
        for binding in manifest.bindings
    ]
    return lines + _render_table(["Role", "Port", "Named binding", CONTRACT_VERSION_HEADER], rows)


def _render_capabilities(manifest: VersionManifest) -> list[str]:
    lines = ["### Adapter capability manifests", ""]
    if not manifest.capabilities:
        lines.append("No adapter capability manifests are declared yet.")
    else:
        rows = [
            [
                _cell(entry.port, "-"),
                _cell(entry.adapter, "-"),
                _cell(entry.contract_version, "-"),
                _cell(", ".join(entry.required), "-"),
                _cell(", ".join(entry.optional), "-"),
                _cell(entry.status, "-"),
                _cell(entry.proof if entry.status == "supported" else entry.pending_reason, "-"),
            ]
            for entry in manifest.capabilities
        ]
        lines.extend(_render_table(["Port", "Adapter", CONTRACT_VERSION_HEADER, "Required capabilities", "Optional capabilities", "Status", "Proof / pending reason"], rows))
    lines.extend(["", "### Capability deltas", ""])
    if not manifest.capability_deltas:
        lines.append("No capability deltas are recorded yet.")
    else:
        rows = [
            [
                _cell(delta.port, "-"),
                _cell(delta.adapter, "-"),
                _cell(delta.capability, "-"),
                _cell(delta.requirement, "-"),
                _cell(delta.reason, "-"),
                _cell(delta.effect, "-"),
            ]
            for delta in manifest.capability_deltas
        ]
        lines.extend(_render_table(["Port", "Adapter", "Capability", "Requirement", "Reason", "Effect"], rows))
    return lines


def _render_ci_matrix(manifest: VersionManifest) -> list[str]:
    lines = ["### CI cell matrix base cell", ""]
    cell = manifest.ci_matrix.base_cell
    rows = [
        [
            _cell(cell.name, cell.id),
            _cell(cell.id, "-"),
            _cell(cell.stack, "-"),
            _cell(cell.packaging_shape, "-"),
        ]
    ]
    return lines + _render_table(["Cell", "ID", "Stack", "Packaging shape"], rows)


def render_generated_block(manifest: VersionManifest) -> str:
    """Render the complete generated markdown block, markers included."""
    lines: list[str] = [GENERATED_BEGIN, ""]
    lines.extend(_render_reference_stack(manifest))
    lines.append("")
    lines.extend(_render_supported_stacks(manifest))
    lines.append("")
    lines.extend(_render_supported_tuple_table(manifest))
    lines.append("")
    lines.extend(_render_declared_stacks(manifest.supported_stacks))
    lines.append("")
    lines.extend(_render_proof_cells(manifest))
    lines.append("")
    lines.extend(_render_components(manifest))
    lines.append("")
    lines.extend(_render_bindings(manifest))
    lines.append("")
    lines.extend(_render_capabilities(manifest))
    lines.append("")
    lines.extend(_render_ci_matrix(manifest))
    lines.extend(["", GENERATED_END])
    return "\n".join(lines)


def extract_generated_block(docs_text: str) -> str:
    """Return the text from the begin marker through the end marker inclusive."""
    begin_count = docs_text.count(GENERATED_BEGIN)
    end_count = docs_text.count(GENERATED_END)
    if begin_count != 1 or end_count != 1:
        raise VersionManifestError(f"expected exactly one {GENERATED_BEGIN} and one {GENERATED_END} marker, found {begin_count} begin and {end_count} end")
    start = docs_text.index(GENERATED_BEGIN)
    end = docs_text.index(GENERATED_END)
    if end <= start:
        raise VersionManifestError(f"{GENERATED_END} must appear after {GENERATED_BEGIN}")
    return docs_text[start : end + len(GENERATED_END)]


def generated_block_problems(docs_text: str, manifest: VersionManifest) -> list[str]:
    """Return drift problems for *docs_text* against *manifest*; empty means current."""
    try:
        current = extract_generated_block(docs_text)
        expected = render_generated_block(manifest)
    except VersionManifestError as exc:
        return [str(exc)]
    if current != expected:
        return [("docs/version-manifest.md generated tables are out of date with the version manifest; regenerate with `python scripts/generate_version_manifest_tables.py --write`")]
    return []


def apply_generated_block(docs_text: str, manifest: VersionManifest) -> str:
    """Replace the generated block in *docs_text* with freshly rendered tables."""
    current = extract_generated_block(docs_text)
    return docs_text.replace(current, render_generated_block(manifest), 1)


def check_document(docs_path: Path, manifest: VersionManifest) -> list[str]:
    """Return drift problems for *docs_path* against *manifest*."""
    # ``docs_path`` is an operator-supplied CLI path (--docs on this local
    # generator), never user- or model-supplied, so this S8707 taint flow is a
    # false positive: a caller that can name the path can already read it.
    try:
        docs_text = docs_path.read_text(encoding="utf-8")  # NOSONAR pythonsecurity:S8707
    except OSError as exc:
        return [f"cannot read {docs_path}: {exc}"]
    return generated_block_problems(docs_text, manifest)


def write_document(docs_path: Path, manifest: VersionManifest) -> list[str]:
    """Rewrite the generated block in *docs_path*; return problems instead on failure."""
    # ``docs_path`` is an operator-supplied CLI path (--docs on this local
    # generator), never user- or model-supplied, so this S8707 taint flow is a
    # false positive: a caller that can name the path can already read/write it.
    try:
        docs_text = docs_path.read_text(encoding="utf-8")  # NOSONAR pythonsecurity:S8707
    except OSError as exc:
        return [f"cannot read {docs_path}: {exc}"]
    try:
        updated = apply_generated_block(docs_text, manifest)
    except VersionManifestError as exc:
        return [str(exc)]
    try:
        docs_path.write_text(updated, encoding="utf-8")  # NOSONAR pythonsecurity:S8707
    except OSError as exc:
        return [f"cannot write {docs_path}: {exc}"]
    return []


def _load_manifest(manifest_path: Path | None) -> VersionManifest:
    if manifest_path is None:
        return load_manifest()
    return load_manifest_file(manifest_path)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate and drift-check the version-manifest derived tables.")
    parser.add_argument("--write", action="store_true", help="Rewrite the generated block in the docs page instead of checking it.")
    parser.add_argument("--manifest", type=Path, default=None, help="Manifest path; defaults to the packaged manifest.")
    parser.add_argument("--docs", type=Path, default=DOCS_PATH, help="Documentation page holding the generated block.")
    args = parser.parse_args(argv)

    try:
        manifest = _load_manifest(args.manifest)
    except VersionManifestError as exc:
        print(f"FAILED: version manifest is invalid: {exc}", file=sys.stderr)
        return 1

    if args.write:
        problems = write_document(args.docs, manifest)
        if problems:
            for problem in problems:
                print(f"FAILED: {problem}", file=sys.stderr)
            return 1
        print(f"Regenerated version manifest tables in {args.docs}", file=sys.stderr)
        return 0

    problems = check_document(args.docs, manifest)
    if problems:
        for problem in problems:
            print(f"FAILED: {problem}", file=sys.stderr)
        return 1
    print("Version manifest tables are current", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
