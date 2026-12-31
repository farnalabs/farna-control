"""Architecture guard: version-manifest tables are generated, not hand-edited.

The pinned version manifest at ``backend/src/farna/version_manifest/manifest.yaml``
is the single source for the reference-stack, supported-stack, tuple, component
and capability tables in ``docs/version-manifest.md``. The generated block must
equal a fresh render, and a hand edit must fail the drift check. Unproven stack
tuples stay out of the supported-stack and tuple tables, and a tuple marked
supported without a passing proof cell fails generation.
"""

from __future__ import annotations

import copy
import importlib.util
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from farna.port_contracts import registered_ports
from farna.version_manifest import VersionManifestError, load_manifest, validate_manifest_data

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
_MANIFEST_PATH = _REPO_ROOT / "backend" / "src" / "farna" / "version_manifest" / "manifest.yaml"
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


def _hand_edit_row(text: str, prefix: str, old: str, new: str) -> str:
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if line.startswith(prefix):
            edited = line.replace(old, new)
            assert edited != line, f"the {prefix!r} row no longer contains {old!r}"
            lines[index] = edited
            suffix = "\n" if text.endswith("\n") else ""
            return "\n".join(lines) + suffix
    raise AssertionError(f"generated tables do not contain the {prefix!r} row")


def test_hand_edited_generated_table_fails_the_drift_check(tmp_path: Path) -> None:
    manifest = load_manifest()
    docs_text = _DOCS.read_text(encoding="utf-8")
    hand_edited = _hand_edit_row(docs_text, "| Farna Control application |", " | present |", " | edited |")
    edited_path = tmp_path / "version-manifest.md"
    edited_path.write_text(hand_edited, encoding="utf-8")

    problems = GENERATOR.generated_block_problems(edited_path.read_text(encoding="utf-8"), manifest)

    assert problems, "a hand-edited generated table must fail the drift check"


def test_hand_edited_reference_stack_binding_fails_the_drift_check(tmp_path: Path) -> None:
    manifest = load_manifest()
    docs_text = _DOCS.read_text(encoding="utf-8")
    hand_edited = _hand_edit_row(docs_text, "| Beta reference stack | 1.0.0 | python-uv-pytest | tracker |", "| contract-reference:tracker |", "| contract-reference:edited |")
    edited_path = tmp_path / "version-manifest.md"
    edited_path.write_text(hand_edited, encoding="utf-8")

    problems = GENERATOR.generated_block_problems(edited_path.read_text(encoding="utf-8"), manifest)

    assert problems, "a hand-edited reference-stack binding must fail the drift check"


def test_generated_compatibility_table_matches_every_declared_component_stack_pair() -> None:
    manifest = load_manifest()
    rendered = GENERATOR.render_generated_block(manifest)
    compatibility_section = rendered.split("### Component compatibility declarations", maxsplit=1)[1].split("### Named bindings", maxsplit=1)[0]

    for component in (*manifest.components, manifest.farna_router):
        for declaration in component.compatibility:
            assert f"| {component.id} | {declaration.stack_tuple} | {declaration.status} |" in compatibility_section


def test_manifest_compatibility_change_fails_the_generated_tables_drift_check() -> None:
    data: dict[str, Any] = yaml.safe_load(_MANIFEST_PATH.read_text(encoding="utf-8"))
    data = copy.deepcopy(data)
    data["components"][0]["compatibility"][1]["status"] = "incompatible"
    data["components"][0]["compatibility"][1]["reason"] = "Seeded reason"
    data["components"][0]["compatibility"][1].pop("versions")
    changed = validate_manifest_data(data)
    docs_text = _DOCS.read_text(encoding="utf-8")

    problems = GENERATOR.generated_block_problems(docs_text, changed)

    assert problems


def test_unsupported_tuples_are_absent_from_the_supported_and_tuple_tables() -> None:
    manifest = load_manifest()
    rendered = GENERATOR.render_generated_block(manifest)
    supported_start = rendered.index("### Supported stack tuples")
    tuple_start = rendered.index("### Supported-stack tuple versions")
    declared_start = rendered.index("### Declared stack tuples not yet supported")
    supported_section = rendered[supported_start:tuple_start]
    tuple_section = rendered[tuple_start:declared_start]

    for stack in manifest.supported_stacks:
        if stack.status != "supported":
            assert stack.id not in supported_section
            assert stack.id not in tuple_section


def test_reference_stack_table_lists_every_closed_port_binding() -> None:
    manifest = load_manifest()
    rendered = GENERATOR.render_generated_block(manifest)
    reference_section = rendered.split("### Supported stack tuples", maxsplit=1)[0]

    assert [binding.port for binding in manifest.reference_stack.bindings] == [port.value for port in registered_ports()]
    for binding in manifest.reference_stack.bindings:
        assert f"| {binding.port} | {binding.adapter} |" in reference_section


def test_generated_block_carries_all_required_tables() -> None:
    manifest = load_manifest()
    rendered = GENERATOR.render_generated_block(manifest)

    assert "### Reference stack bindings" in rendered
    assert "### Supported stack tuples" in rendered
    assert "### Supported-stack tuple versions" in rendered
    assert "### Declared stack tuples not yet supported" in rendered
    assert "### Proof cells" in rendered
    assert "### Component inventory" in rendered
    assert "### Component compatibility declarations" in rendered
    assert "### Named bindings" in rendered
    assert "### Adapter capability manifests" in rendered
    assert "### Capability deltas" in rendered
    assert "### CI cell matrix base cell" in rendered


def test_unproven_tuple_marked_supported_fails_generation(tmp_path: Path) -> None:
    data: dict[str, Any] = yaml.safe_load(_MANIFEST_PATH.read_text(encoding="utf-8"))
    data = copy.deepcopy(data)
    data["supported_stacks"][0]["status"] = "supported"
    for key in ("repository_probe", "declined_outcome", "pending_reason"):
        data["supported_stacks"][0][key] = "declared"
    manifest_path = tmp_path / "manifest.yaml"
    manifest_path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")

    with pytest.raises(VersionManifestError, match="not a passing proof cell"):
        validate_manifest_data(data)
    assert GENERATOR.main(["--manifest", str(manifest_path), "--docs", str(_DOCS)]) == 1


def test_every_supported_stack_has_a_dedicated_end_to_end_test() -> None:
    manifest = load_manifest()

    problems = GENERATOR.supported_stack_e2e_test_problems(manifest)

    assert not problems, "\n".join(problems)


def test_supported_stack_end_to_end_test_gate_rejects_missing_and_accepts_dedicated_test(tmp_path: Path) -> None:
    data: dict[str, Any] = yaml.safe_load(_MANIFEST_PATH.read_text(encoding="utf-8"))
    data = copy.deepcopy(data)
    for existing in data["supported_stacks"]:
        if existing["status"] == "supported":
            existing["status"] = "not_yet_supported"
            existing["pending_reason"] = "not under test"
            for component in (*data["components"], data["farna_router"]):
                for declaration in component.get("compatibility", []):
                    if declaration.get("stack_tuple") == existing["id"] and declaration.get("status") == "compatible":
                        declaration["status"] = "incompatible"
                        declaration.pop("versions", None)
                        declaration["reason"] = "not under test"
    data["supported_stacks"].append(
        {
            "id": "fake-stack",
            "name": "Fake supported stack",
            "milestone": "v1",
            "status": "supported",
            "versions": {
                "language": "1.2.3",
                "toolchain": "1.2.3",
                "package_manager": "1.2.3",
                "test": "1.2.3",
                "lint": "1.2.3",
            },
            "support_window": "Version 1.2 through 1.x",
            "repository_probe": "Pass: the fake probe discovers commands with provenance",
            "declined_outcome": "Decline with a named reason shown in the wizard",
            "proof_cell": "fake-stack-base",
            "pending_reason": None,
        },
    )
    for component in (*data["components"], data["farna_router"]):
        component.setdefault("compatibility", []).append(
            {
                "stack_tuple": "fake-stack",
                "status": "compatible",
                "versions": ["1.2.3"],
            },
        )
    data["proof_cells"].append(
        {
            "id": "fake-stack-base",
            "kind": "base_end_to_end",
            "stack": "fake-stack",
            "status": "passed",
            "evidence": "verified by test_fake_stack_end_to_end",
            "note": None,
        },
    )
    manifest = validate_manifest_data(data)
    test_file = tmp_path / "test_fake_stack.py"

    problems = GENERATOR.supported_stack_e2e_test_problems(manifest, tests_root=tmp_path)
    assert problems, "a supported stack without a dedicated end-to-end test must fail generation"

    test_file.write_text(
        "def test_fake_stack_end_to_end() -> None:\n    stack = 'fake-stack'\n    assert stack == 'fake-stack'\n",
        encoding="utf-8",
    )
    assert not GENERATOR.supported_stack_e2e_test_problems(manifest, tests_root=tmp_path)


def test_product_version_components_reference_pyproject_without_duplicating_version() -> None:
    manifest = load_manifest()
    components = {component.id: component for component in manifest.components}

    for component_id in ("control_plane", "worker"):
        component = components[component_id]
        assert component.version is None
        assert component.version_source == "backend/pyproject.toml [project].version"
