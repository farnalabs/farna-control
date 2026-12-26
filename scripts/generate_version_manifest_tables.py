#!/usr/bin/env python3
"""Generate and drift-check the tables derived from the pinned version manifest.

The manifest lives at ``backend/src/farna/version_manifest/manifest.yaml``. This
script renders the reference-stack, supported-stack, supported-stack tuple,
component, named binding, capability, proof-cell and CI cell matrix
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
import ast
import re
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
BACKEND_SRC = REPO_ROOT / "backend" / "src"
DOCS_PATH = REPO_ROOT / "docs" / "version-manifest.md"
TESTS_ROOT = REPO_ROOT / "backend" / "tests"

if str(BACKEND_SRC) not in sys.path:
    sys.path.insert(0, str(BACKEND_SRC))

from farna.reference_stack import install_reference_stack
from farna.version_manifest import (
    TUPLE_VERSION_KEYS,
    ProofCell,
    StackTuple,
    VersionManifest,
    VersionManifestError,
    is_exact_version,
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


def _require_supported_stack_evidence(stack: StackTuple, proofs: Mapping[str, ProofCell]) -> ProofCell:
    prefix = f"supported stack {stack.id!r}"
    missing = [key for key in TUPLE_VERSION_KEYS if not (stack.versions.get(key) or "").strip()]
    if missing:
        raise VersionManifestError(f"{prefix} is missing exact version(s) for: {', '.join(missing)}")
    for key in TUPLE_VERSION_KEYS:
        value = stack.versions.get(key)
        if value is not None and not is_exact_version(value):
            raise VersionManifestError(f"{prefix} {key} version {value!r} is not an exact numeric version")
    if not (stack.support_window or "").strip():
        raise VersionManifestError(f"{prefix} must record a support window")
    if not (stack.repository_probe or "").strip():
        raise VersionManifestError(f"{prefix} must record the repository probe outcome")
    if not (stack.declined_outcome or "").strip():
        raise VersionManifestError(f"{prefix} must record the declined outcome")
    if not (stack.proof_cell or "").strip():
        raise VersionManifestError(f"{prefix} must record a passing proof cell")
    proof = proofs.get(stack.proof_cell or "")
    if proof is None or proof.status != "passed" or proof.stack != stack.id:
        raise VersionManifestError(f"{prefix} has no passing proof cell and must not be listed as supported")
    return proof


def supported_stack_rows(manifest: VersionManifest) -> tuple[tuple[StackTuple, ProofCell], ...]:
    """Return ``(stack, proof_cell)`` rows for supported stacks with full evidence.

    The supported-stack generation check rejects any entry marked ``supported``
    that lacks an exact version for every tuple tool, a support window, the
    repository probe and declined outcomes, or a passing proof cell owned by that
    same stack. A tuple missing any of those fails generation with a named error
    instead of being rendered as supported.
    """
    proofs = {cell.id: cell for cell in manifest.proof_cells}
    rows: list[tuple[StackTuple, ProofCell]] = []
    for stack in manifest.supported_stacks:
        if stack.status != "supported":
            continue
        rows.append((stack, _require_supported_stack_evidence(stack, proofs)))
    return tuple(rows)


def _test_function_names(path: Path) -> tuple[str, ...]:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError, UnicodeDecodeError):
        return ()
    names: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        if not node.name.startswith("test_"):
            continue
        if "end_to_end" not in node.name and "e2e" not in node.name:
            continue
        decorators = " ".join(ast.unparse(decorator) for decorator in node.decorator_list)
        if "skip" in decorators or "xfail" in decorators:
            continue
        names.append(node.name)
    return tuple(names)


def _module_test_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return ""


def supported_stack_e2e_test_problems(manifest: VersionManifest, tests_root: Path | None = None) -> list[str]:
    """Return missing dedicated end-to-end-test problems for supported stacks.

    Each supported tuple must ship its own end-to-end test: a test module under
    the test root that names the stack tuple, defines a non-skipped
    ``end_to_end``/``e2e`` test function, and has that function named in the
    tuple's proof cell evidence. An added tuple without that test fails the gate.
    """
    root = TESTS_ROOT if tests_root is None else tests_root
    proofs = {cell.id: cell for cell in manifest.proof_cells}
    test_modules = [(path, _module_test_text(path)) for path in sorted(root.rglob("test_*.py")) if path.is_file()]
    problems: list[str] = []
    for stack in manifest.supported_stacks:
        if stack.status != "supported":
            continue
        proof = proofs.get(stack.proof_cell or "")
        if proof is None:
            problems.append(f"supported stack {stack.id!r} has no declared proof cell to bind an end-to-end test")
            continue
        evidence = proof.evidence or ""
        matched = False
        for path, text in test_modules:
            if stack.id not in text:
                continue
            names = _test_function_names(path)
            if any(re.search(rf"\b{re.escape(name)}\b", evidence) for name in names):
                matched = True
                break
        if not matched:
            problems.append(
                f"supported stack {stack.id!r} proof cell {proof.id!r} has no dedicated end-to-end test naming the stack in a test module and the test function in its evidence",
            )
    return problems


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
    lines = ["### Named bindings", ""]
    if not manifest.bindings:
        lines.append("No named bindings are declared yet.")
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

    e2e_problems = supported_stack_e2e_test_problems(manifest)
    if e2e_problems:
        for problem in e2e_problems:
            print(f"FAILED: {problem}", file=sys.stderr)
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
