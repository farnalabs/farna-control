"""End-to-end supported-stack proof for TypeScript with pnpm and vitest (STACK-05).

This module is the recorded proof cell ``typescript-pnpm-vitest-base``. It
verifies the committed proof receipt minted by
``scripts/run_typescript_stack_proof.py`` from a real pinned execution of the
repository probe, pnpm, vitest, eslint and the TypeScript compiler against the
committed TypeScript fixture repository under
``backend/tests/fixtures/typescript_supported_stack/fixture``, and it covers the
repository probe pass, the JavaScript-without-TypeScript named decline and the
generated supported-stack tables. ``test_typescript_supported_stack_live_proof_reproduces_receipt``
re-executes the proof against the fixture and compares the result with the
committed receipt where the pinned Node 26 toolchain is available.

The receipt records ``unavailable`` provenance for the governed ticket-to-PR run
(WIZ-05) and the TypeScript workspace rules projection (RULES-04): neither is
claimed by this proof cell. The Beta Python proof tuple and its not-run proof
cell stay intact.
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
    DeclineReason,
    ProbeOutcome,
    probe_repository_path,
)
from farna.version_manifest import VersionManifestError, load_manifest, validate_manifest_data

REPO_ROOT = Path(__file__).resolve().parents[3]
FRONTEND_ROOT = REPO_ROOT / "frontend"
MANIFEST_PATH = REPO_ROOT / "backend" / "src" / "farna" / "version_manifest" / "manifest.yaml"
DOCS_PATH = REPO_ROOT / "docs" / "version-manifest.md"
GENERATOR_PATH = REPO_ROOT / "scripts" / "generate_version_manifest_tables.py"
PROOF_SCRIPT_PATH = REPO_ROOT / "scripts" / "run_typescript_stack_proof.py"
FIXTURE_ROOT = REPO_ROOT / "backend" / "tests" / "fixtures" / "typescript_supported_stack" / "fixture"
RECEIPT_PATH = REPO_ROOT / "backend" / "tests" / "fixtures" / "typescript_supported_stack" / "receipt.json"
RECEIPT_RELATIVE_PATH = "backend/tests/fixtures/typescript_supported_stack/receipt.json"

_TYPESCRIPT_STACK_ID = TYPESCRIPT_PNPM_VITEST_STACK_ID
_PROOF_CELL_ID = "typescript-pnpm-vitest-base"
_E2E_TEST_NAME = "test_typescript_pnpm_vitest_supported_stack_end_to_end"
_LIVE_TEST_NAME = "test_typescript_supported_stack_live_proof_reproduces_receipt"


def _load_module(path: Path, name: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


GENERATOR = _load_module(GENERATOR_PATH, "generate_version_manifest_tables_typescript_proof")
PROOF_SCRIPT = _load_module(PROOF_SCRIPT_PATH, "run_typescript_stack_proof_under_test")


def _manifest_data() -> dict[str, Any]:
    data = yaml.safe_load(MANIFEST_PATH.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return copy.deepcopy(data)


def _receipt() -> dict[str, Any]:
    loaded = json.loads(RECEIPT_PATH.read_text(encoding="utf-8"))
    assert isinstance(loaded, dict)
    return loaded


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


def _write_javascript_repository(root: Path) -> None:
    root.mkdir()
    package = json.dumps(
        {
            "name": "javascript-only",
            "packageManager": "pnpm@12.31.0",
            "devDependencies": {"eslint": "^10.10.0", "vitest": "^5.0.0"},
        },
    )
    (root / "package.json").write_text(package, encoding="utf-8")
    (root / "pnpm-lock.yaml").write_text("", encoding="utf-8")
    (root / "vitest.config.ts").write_text("", encoding="utf-8")
    (root / "eslint.config.mjs").write_text("", encoding="utf-8")


def test_typescript_pnpm_vitest_supported_stack_end_to_end(tmp_path: Path) -> None:
    manifest = load_manifest()
    stack = next(candidate for candidate in manifest.supported_stacks if candidate.id == _TYPESCRIPT_STACK_ID)
    pins = PROOF_SCRIPT.fixture_pin_versions(FIXTURE_ROOT)

    assert stack.name == "TypeScript with pnpm and vitest"
    assert stack.milestone == "v1"
    assert stack.status == "supported"
    assert stack.versions == pins
    assert _frontend_lock_pins() == pins
    assert stack.support_window is not None
    assert "Node 26" in stack.support_window
    assert stack.repository_probe is not None
    assert "TypeScript linkage" in stack.repository_probe
    assert stack.declined_outcome is not None
    assert "TypeScript linkage" in stack.declined_outcome
    assert stack.proof_cell == _PROOF_CELL_ID

    proof_cell = next(cell for cell in manifest.proof_cells if cell.id == _PROOF_CELL_ID)
    assert proof_cell.kind == "base_end_to_end"
    assert proof_cell.stack == _TYPESCRIPT_STACK_ID
    assert proof_cell.status == "passed"
    assert proof_cell.evidence is not None
    assert _E2E_TEST_NAME in proof_cell.evidence
    assert _LIVE_TEST_NAME in proof_cell.evidence
    assert RECEIPT_RELATIVE_PATH in proof_cell.evidence
    assert "scripts/run_typescript_stack_proof.py" in proof_cell.evidence

    probe_result = probe_repository_path(_TYPESCRIPT_STACK_ID, FIXTURE_ROOT)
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
    probe_fields = {record.field for record in probe_result.evidence}
    assert "language.typescript.dependency" in probe_fields
    assert "language.typescript.config" in probe_fields
    for record in probe_result.evidence:
        assert record.provenance_class.value == "observed"

    frontend_probe = probe_repository_path(_TYPESCRIPT_STACK_ID, FRONTEND_ROOT)
    assert frontend_probe.outcome is ProbeOutcome.PASS
    assert frontend_probe.stack_id == _TYPESCRIPT_STACK_ID
    assert frontend_probe.reason_code is None

    javascript_root = tmp_path / "javascript-repository"
    _write_javascript_repository(javascript_root)
    decline_result = probe_repository_path(_TYPESCRIPT_STACK_ID, javascript_root)
    assert decline_result.outcome is ProbeOutcome.DECLINE
    assert decline_result.reason_code is DeclineReason.REPOSITORY_UNRECOGNISED
    assert decline_result.reason is not None
    assert "typescript" in decline_result.reason
    assert not decline_result.commands

    receipt = _receipt()
    problems = PROOF_SCRIPT.verify_receipt(receipt, manifest, FIXTURE_ROOT)
    assert not problems, "\n".join(problems)
    digest = receipt["receipt_digest"]
    assert isinstance(digest, str)
    assert digest in proof_cell.evidence
    assert receipt["schema"] == PROOF_SCRIPT.RECEIPT_SCHEMA
    assert receipt["proof_cell"] == _PROOF_CELL_ID
    assert receipt["kind"] == "base_end_to_end"
    assert receipt["passed"] is True

    commands = {entry["role"]: entry for entry in receipt["commands"]}
    assert set(commands) == {role.value for role in CommandRole}
    assert commands["toolchain"]["command"] == "pnpm install --frozen-lockfile"
    assert commands["test"]["command"] == "pnpm exec vitest run"
    assert commands["lint"]["command"] == "pnpm exec eslint ."
    for entry in receipt["commands"]:
        assert entry["exit_code"] == 0
        assert len(entry["provenance"]) == 1
        provenance_record = entry["provenance"][0]
        assert provenance_record["provenance_class"] == "derived"
        assert provenance_record["method"] == TYPESCRIPT_PNPM_VITEST_PROBE_METHOD
        assert provenance_record["value"] == entry["command"]
        observation_fields = {record["field"] for record in entry["observations"]}
        assert f"command.{entry['role']}.exit_code" in observation_fields
        for record in entry["observations"]:
            assert record["provenance_class"] == "observed"
    test_observations = {record["field"]: record["value"] for record in commands["test"]["observations"]}
    assert test_observations["command.test.output"] == "Test Files 1 passed (1) | Tests 1 passed (1)"

    assert receipt["installed_versions"] == {
        "typescript": pins["language"],
        "vitest": pins["test"],
        "eslint": pins["lint"],
        "pnpm": pins["toolchain"],
    }
    assert receipt["environment"]["node_major"] == 26
    assert receipt["environment"]["pnpm_version"] == pins["toolchain"]
    assert receipt["environment"]["node_version"].startswith("v26.")

    conformance = receipt["conformance"]
    assert conformance["passed"] is True
    check_ids = tuple(check["id"] for check in conformance["checks"])
    assert check_ids == PROOF_SCRIPT.CONFORMANCE_CHECK_IDS
    for check in conformance["checks"]:
        assert check["status"] == "passed"
        assert check["observations"]
    node_check = next(check for check in conformance["checks"] if check["id"] == "node_runtime_matches_support_window")
    assert [observation["field"] for observation in node_check["observations"]] == ["environment.node_major"]
    unclaimed = receipt["unclaimed"]
    assert [entry["field"] for entry in unclaimed] == ["governed_ticket_to_pr_run", "typescript_workspace_rules_projection"]
    for entry in unclaimed:
        assert entry["provenance_class"] == "unavailable"
        assert entry["reason"]

    rendered = GENERATOR.render_generated_block(manifest)
    supported_start = rendered.index("### Supported stack tuples")
    tuple_start = rendered.index("### Supported-stack tuple versions")
    declared_start = rendered.index("### Declared stack tuples not yet supported")
    proof_start = rendered.index("### Proof cells")
    components_start = rendered.index("### Component inventory")
    supported_section = rendered[supported_start:tuple_start]
    tuple_section = rendered[tuple_start:declared_start]
    declared_section = rendered[declared_start:proof_start]
    proof_section = rendered[proof_start:components_start]
    assert "| TypeScript with pnpm and vitest | typescript-pnpm-vitest | v1 |" in supported_section
    assert f"| {_PROOF_CELL_ID} |" in supported_section
    tuple_row = f"| TypeScript with pnpm and vitest | typescript-pnpm-vitest | {pins['language']} | {pins['toolchain']} | {pins['package_manager']} | {pins['test']} | {pins['lint']} |"
    assert tuple_row in tuple_section
    assert f"| {_PROOF_CELL_ID} | base_end_to_end | typescript-pnpm-vitest | passed |" in proof_section
    assert digest in proof_section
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
    assert stack["status"] == "supported"
    proof = next(cell for cell in data["proof_cells"] if cell["id"] == _PROOF_CELL_ID)
    proof["status"] = "not_run"
    proof["evidence"] = None
    proof["note"] = "proof execution has not run"

    with pytest.raises(VersionManifestError, match="not a passing proof cell"):
        validate_manifest_data(data)


def test_typescript_supported_stack_receipt_tampering_is_rejected() -> None:
    manifest = load_manifest()
    receipt = _receipt()

    bad_exit = copy.deepcopy(receipt)
    bad_exit["commands"][0]["exit_code"] = 1
    bad_exit["receipt_digest"] = PROOF_SCRIPT.canonical_digest(PROOF_SCRIPT.receipt_body(bad_exit))
    exit_problems = PROOF_SCRIPT.verify_receipt(bad_exit, manifest, FIXTURE_ROOT)
    assert any("did not exit 0" in problem for problem in exit_problems)

    bad_version = copy.deepcopy(receipt)
    bad_version["installed_versions"]["vitest"] = "0.0.0"
    version_problems = PROOF_SCRIPT.verify_receipt(bad_version, manifest, FIXTURE_ROOT)
    assert any("installed vitest version" in problem for problem in version_problems)
    assert any("receipt digest" in problem for problem in version_problems)

    bad_fixture = copy.deepcopy(receipt)
    bad_fixture["fixture"]["tree_sha256"] = "sha256:" + "0" * 64
    bad_fixture["receipt_digest"] = PROOF_SCRIPT.canonical_digest(PROOF_SCRIPT.receipt_body(bad_fixture))
    fixture_problems = PROOF_SCRIPT.verify_receipt(bad_fixture, manifest, FIXTURE_ROOT)
    assert any("fixture digest" in problem for problem in fixture_problems)


def test_typescript_supported_stack_live_proof_reproduces_receipt() -> None:
    unavailable = PROOF_SCRIPT.live_toolchain_unavailable_reason()
    if unavailable is not None:
        pytest.skip(f"live TypeScript proof not run: {unavailable}")
    live_receipt = PROOF_SCRIPT.run_typescript_stack_proof(FIXTURE_ROOT, timeout_seconds=300)
    committed = _receipt()
    for key in (
        "schema",
        "proof_cell",
        "kind",
        "stack",
        "fixture",
        "repository_probe",
        "installed_versions",
        "commands",
        "conformance",
        "unclaimed",
        "passed",
    ):
        assert live_receipt[key] == committed[key], f"live TypeScript proof differs from the committed receipt at {key}"
    assert live_receipt["environment"]["node_major"] == committed["environment"]["node_major"]
    assert live_receipt["environment"]["pnpm_version"] == committed["environment"]["pnpm_version"]
