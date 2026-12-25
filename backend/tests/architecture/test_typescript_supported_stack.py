"""End-to-end supported-stack proof for TypeScript with pnpm and vitest (STACK-05).

This test is the recorded proof cell ``typescript-pnpm-vitest-base``. It drives
the supported-stack contract end to end against the repository: the pinned
version manifest tuple and its exact repository pins, the repository probe over
the real ``frontend/`` TypeScript repository, and the generated supported-stack
and proof-cell tables with their drift check. It does not execute the
discovered pnpm, vitest or eslint commands and does not claim the governed
ticket-to-PR run or the TypeScript workspace rules projection. The Python proof
tuple and its not-run proof cell stay intact.
"""

from __future__ import annotations

import copy
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from farna.core.repository_probe import (
    TYPESCRIPT_PNPM_VITEST_PROBE_METHOD,
    TYPESCRIPT_PNPM_VITEST_STACK_ID,
    CommandRole,
    ProbeOutcome,
    probe_repository_path,
)
from farna.version_manifest import VersionManifestError, load_manifest, validate_manifest_data

REPO_ROOT = Path(__file__).resolve().parents[3]
FRONTEND_ROOT = REPO_ROOT / "frontend"
MANIFEST_PATH = REPO_ROOT / "backend" / "src" / "farna" / "version_manifest" / "manifest.yaml"
DOCS_PATH = REPO_ROOT / "docs" / "version-manifest.md"
GENERATOR_PATH = REPO_ROOT / "scripts" / "generate_version_manifest_tables.py"

_TYPESCRIPT_STACK_ID = TYPESCRIPT_PNPM_VITEST_STACK_ID
_PROOF_CELL_ID = "typescript-pnpm-vitest-base"


def _load_generator() -> Any:
    spec = importlib.util.spec_from_file_location("generate_version_manifest_tables_typescript_proof", GENERATOR_PATH)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {GENERATOR_PATH}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


GENERATOR = _load_generator()


def _manifest_data() -> dict[str, Any]:
    data = yaml.safe_load(MANIFEST_PATH.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return copy.deepcopy(data)


def _frontend_lock_pins() -> dict[str, str]:
    package_json = json.loads((FRONTEND_ROOT / "package.json").read_text(encoding="utf-8"))
    package_manager = package_json["packageManager"]
    assert isinstance(package_manager, str)
    assert package_manager.startswith("pnpm@")
    documents = list(yaml.safe_load_all((FRONTEND_ROOT / "pnpm-lock.yaml").read_text(encoding="utf-8")))
    lock = next(document for document in documents if isinstance(document, dict) and "settings" in document)
    dev_dependencies = lock["importers"]["."]["devDependencies"]
    typescript_version = str(dev_dependencies["typescript"]["version"]).rsplit("@", maxsplit=1)[-1]
    vitest_version = str(dev_dependencies["vitest"]["version"]).split("(", maxsplit=1)[0]
    eslint_version = str(dev_dependencies["eslint"]["version"]).split("(", maxsplit=1)[0]
    packages = lock["packages"]
    assert f"@typescript/typescript6@{typescript_version}" in packages
    assert f"vitest@{vitest_version}" in packages
    assert f"eslint@{eslint_version}" in packages
    return {
        "language": typescript_version,
        "toolchain": package_manager.split("@", maxsplit=1)[1],
        "package_manager": package_manager.split("@", maxsplit=1)[1],
        "test": vitest_version,
        "lint": eslint_version,
    }


def test_typescript_supported_stack_end_to_end() -> None:
    manifest = load_manifest()
    stack = next(candidate for candidate in manifest.supported_stacks if candidate.id == _TYPESCRIPT_STACK_ID)
    pins = _frontend_lock_pins()

    assert stack.name == "TypeScript with pnpm and vitest"
    assert stack.milestone == "v1"
    assert stack.status == "supported"
    assert stack.versions == pins
    assert stack.support_window is not None
    assert "Node 26" in stack.support_window
    assert stack.repository_probe is not None
    assert stack.declined_outcome is not None
    assert stack.proof_cell == _PROOF_CELL_ID

    proof_cell = next(cell for cell in manifest.proof_cells if cell.id == _PROOF_CELL_ID)
    assert proof_cell.kind == "base_end_to_end"
    assert proof_cell.stack == _TYPESCRIPT_STACK_ID
    assert proof_cell.status == "passed"
    assert proof_cell.evidence is not None
    assert "test_typescript_supported_stack_end_to_end" in proof_cell.evidence

    probe_result = probe_repository_path(_TYPESCRIPT_STACK_ID, FRONTEND_ROOT)
    assert probe_result.outcome is ProbeOutcome.PASS
    assert probe_result.stack_name == "TypeScript with pnpm and vitest"
    assert probe_result.reason_code is None
    by_role = {command.role: command for command in probe_result.commands}
    assert set(by_role) == set(CommandRole)
    assert by_role[CommandRole.TOOLCHAIN].command == "pnpm install --frozen-lockfile"
    assert by_role[CommandRole.TEST].command == "pnpm exec vitest run"
    assert by_role[CommandRole.LINT].command == "pnpm exec eslint ."
    for command in probe_result.commands:
        assert command.provenance.provenance_class.value == "derived"
        assert command.provenance.method == TYPESCRIPT_PNPM_VITEST_PROBE_METHOD
        assert command.provenance.value == command.command
        assert command.evidence
        for record in command.evidence:
            assert record.provenance_class.value == "observed"
    assert probe_result.evidence
    for record in probe_result.evidence:
        assert record.provenance_class.value == "observed"

    rendered = GENERATOR.render_generated_block(manifest)
    supported_start = rendered.index("### Supported stack tuples")
    tuple_start = rendered.index("### Supported-stack tuple versions")
    declared_start = rendered.index("### Declared stack tuples not yet supported")
    proof_start = rendered.index("### Proof cells")
    components_start = rendered.index("### Component inventory")
    supported_section = rendered[supported_start:tuple_start]
    tuple_section = rendered[tuple_start:declared_start]
    proof_section = rendered[proof_start:components_start]
    declared_section = rendered[declared_start:proof_start]
    assert "| TypeScript with pnpm and vitest | typescript-pnpm-vitest | v1 |" in supported_section
    assert f"| {_PROOF_CELL_ID} |" in supported_section
    tuple_row = f"| TypeScript with pnpm and vitest | typescript-pnpm-vitest | {pins['language']} | {pins['toolchain']} | {pins['package_manager']} | {pins['test']} | {pins['lint']} |"
    assert tuple_row in tuple_section
    assert f"| {_PROOF_CELL_ID} | base_end_to_end | typescript-pnpm-vitest | passed |" in proof_section
    assert "| Python with uv and pytest | python-uv-pytest | Beta | not_yet_supported |" in declared_section
    assert not GENERATOR.check_document(DOCS_PATH, manifest)

    python_stack = next(candidate for candidate in manifest.supported_stacks if candidate.id == "python-uv-pytest")
    assert python_stack.status == "not_yet_supported"
    assert python_stack.proof_cell == "beta-reference-stack-base"
    beta_proof = next(cell for cell in manifest.proof_cells if cell.id == "beta-reference-stack-base")
    assert beta_proof.status == "not_run"
    assert manifest.reference_stack.stack_tuple == "python-uv-pytest"


def test_typescript_supported_stack_proof_cell_is_required_for_supported_status() -> None:
    data = _manifest_data()
    stack = next(candidate for candidate in data["supported_stacks"] if candidate["id"] == _TYPESCRIPT_STACK_ID)
    proof = next(cell for cell in data["proof_cells"] if cell["id"] == _PROOF_CELL_ID)
    proof["status"] = "not_run"
    proof["evidence"] = None
    proof["note"] = "proof execution has not run"

    with pytest.raises(VersionManifestError, match="not a passing proof cell"):
        validate_manifest_data(data)
    assert stack["status"] == "supported"
