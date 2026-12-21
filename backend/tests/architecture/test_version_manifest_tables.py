"""Architecture guard: version-manifest tables are generated, not hand-edited.

The pinned version manifest at ``backend/src/farna/version_manifest/manifest.yaml``
is the single source for the supported-stack, component and capability tables in
``docs/version-manifest.md``. The generated block must equal a fresh render, and
a hand edit must fail the drift check. Unproven stack tuples stay out of the
supported-stack table.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

from farna.version_manifest import load_manifest

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
_DOCS = _REPO_ROOT / "docs" / "version-manifest.md"
_GENERATOR_PATH = _REPO_ROOT / "scripts" / "generate_version_manifest_tables.py"


def _load_generator():
    spec = importlib.util.spec_from_file_location("generate_version_manifest_tables_architecture_under_test", _GENERATOR_PATH)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {_GENERATOR_PATH}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


GENERATOR = _load_generator()


def test_generated_tables_match_the_manifest() -> None:
    manifest = load_manifest()
    docs_text = _DOCS.read_text(encoding="utf-8")

    problems = GENERATOR.generated_block_problems(docs_text, manifest)

    assert not problems, "\n".join(problems)


def _hand_edit_component_row(text: str) -> str:
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if line.startswith("| Control plane |"):
            edited = line.replace(" | present |", " | edited |")
            assert edited != line, "the Control plane row no longer contains its present status cell"
            lines[index] = edited
            suffix = "\n" if text.endswith("\n") else ""
            return "\n".join(lines) + suffix
    raise AssertionError("generated tables do not contain the Control plane row")


def test_hand_edited_generated_table_fails_the_drift_check(tmp_path: Path) -> None:
    manifest = load_manifest()
    docs_text = _DOCS.read_text(encoding="utf-8")
    hand_edited = _hand_edit_component_row(docs_text)
    edited_path = tmp_path / "version-manifest.md"
    edited_path.write_text(hand_edited, encoding="utf-8")

    problems = GENERATOR.generated_block_problems(edited_path.read_text(encoding="utf-8"), manifest)

    assert problems, "a hand-edited generated table must fail the drift check"


def test_unsupported_tuples_are_absent_from_the_supported_stack_table() -> None:
    manifest = load_manifest()
    rendered = GENERATOR.render_generated_block(manifest)
    supported_section = rendered.split("### Declared stack tuples not yet supported", maxsplit=1)[0]

    for stack in manifest.supported_stacks:
        if stack.status != "supported":
            assert stack.id not in supported_section


def test_generated_block_carries_all_required_tables() -> None:
    manifest = load_manifest()
    rendered = GENERATOR.render_generated_block(manifest)

    assert "### Supported stack tuples" in rendered
    assert "### Declared stack tuples not yet supported" in rendered
    assert "### Component inventory" in rendered
    assert "### Beta proof bindings" in rendered
    assert "### Adapter capability manifests" in rendered
    assert "### Capability deltas" in rendered
    assert "### CI cell matrix base cell" in rendered


def test_product_version_components_reference_pyproject_without_duplicating_version() -> None:
    manifest = load_manifest()
    components = {component.id: component for component in manifest.components}

    for component_id in ("control_plane", "worker"):
        component = components[component_id]
        assert component.version is None
        assert component.version_source == "backend/pyproject.toml [project].version"
