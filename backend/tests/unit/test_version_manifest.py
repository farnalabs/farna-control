"""Unit tests for the pinned version manifest and its generated tables."""

from __future__ import annotations

import copy
import importlib.util
import json
import sys
import textwrap
from pathlib import Path
from typing import Any

import pytest
import yaml

import farna.version_manifest as version_manifest
from farna.port_contracts import registered_ports
from farna.version_manifest import (
    REQUIRED_COMPONENT_IDS,
    REQUIRED_DELTA_FIELDS,
    TUPLE_VERSION_KEYS,
    VersionManifestError,
    load_manifest,
    load_manifest_file,
    validate_manifest_data,
)

for _parent in Path(__file__).resolve().parents:
    if (_parent / "scripts" / "generate_version_manifest_tables.py").exists():
        REPO_ROOT = _parent
        break
else:
    raise RuntimeError("Could not find repo root (scripts/generate_version_manifest_tables.py)")

MANIFEST_PATH = REPO_ROOT / "backend" / "src" / "farna" / "version_manifest" / "manifest.yaml"
DOCS_PATH = REPO_ROOT / "docs" / "version-manifest.md"
GENERATOR_PATH = REPO_ROOT / "scripts" / "generate_version_manifest_tables.py"


def _load_generator():
    spec = importlib.util.spec_from_file_location("generate_version_manifest_tables_under_test", GENERATOR_PATH)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {GENERATOR_PATH}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


GENERATOR = _load_generator()
GENERATED_BEGIN = GENERATOR.GENERATED_BEGIN
GENERATED_END = GENERATOR.GENERATED_END
apply_generated_block = GENERATOR.apply_generated_block
extract_generated_block = GENERATOR.extract_generated_block
generated_block_problems = GENERATOR.generated_block_problems
render_generated_block = GENERATOR.render_generated_block


def _manifest_data() -> dict[str, Any]:
    data = yaml.safe_load(MANIFEST_PATH.read_text(encoding="utf-8"))
    assert isinstance(data, dict), "manifest YAML must parse to a mapping"
    return copy.deepcopy(data)


def _demote_stack_compatibility(data: dict[str, Any], stack_id: str, reason: str = "stack is not supported in this test") -> None:
    for component in (*data["components"], data["farna_router"]):
        for declaration in component.get("compatibility", []):
            if declaration.get("stack_tuple") == stack_id and declaration.get("status") == "compatible":
                declaration["status"] = "incompatible"
                declaration.pop("versions", None)
                declaration["reason"] = reason


def _promote_stack(data: dict[str, Any], index: int = 0) -> dict[str, Any]:
    stack: dict[str, Any] = data["supported_stacks"][index]
    stack["status"] = "supported"
    stack["versions"] = {
        "language": "3.12.4",
        "toolchain": "0.11.13",
        "package_manager": "0.11.13",
        "test": "9.1.1",
        "lint": "0.17.7",
    }
    stack["support_window"] = "Python 3.12 through 2026-12-31"
    stack["repository_probe"] = "pass: uv, pytest and ruff discovered"
    stack["declined_outcome"] = "Unsupported repository: no Python toolchain discovered"
    proof_cell_id = stack.get("proof_cell") or f"{stack['id']}-base"
    stack["proof_cell"] = proof_cell_id
    stack["pending_reason"] = None
    proofs = data.setdefault("proof_cells", [])
    for cell in proofs:
        if cell.get("id") == proof_cell_id:
            cell["stack"] = stack["id"]
            cell["status"] = "passed"
            cell["evidence"] = "recorded passing base end-to-end cell"
            cell.pop("note", None)
            break
    else:
        proofs.append(
            {
                "id": proof_cell_id,
                "kind": "base_end_to_end",
                "stack": stack["id"],
                "status": "passed",
                "evidence": "recorded passing base end-to-end cell",
                "note": None,
            }
        )
    return stack


def _delta() -> dict[str, Any]:
    return {
        "port": "runtime",
        "adapter": "local_docker",
        "capability": "workspace_exec",
        "requirement": "optional",
        "reason": "workspace exec is not enabled for this profile",
        "effect": "runs proceed without the capability",
    }


def _capability(**overrides: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "port": "runtime",
        "adapter": "local_docker",
        "contract_version": "1.0",
        "required": ["workspace_create"],
        "optional": [],
        "status": "pending",
        "proof": None,
        "pending_reason": "conformance proof not recorded yet",
    }
    entry.update(overrides)
    return entry


def _hand_edit_component_row(text: str) -> str:
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if line.startswith("| Farna Control application |"):
            edited = line.replace(" | present |", " | edited |")
            assert edited != line, "the Farna Control application row no longer contains its present status cell"
            lines[index] = edited
            suffix = "\n" if text.endswith("\n") else ""
            return "\n".join(lines) + suffix
    raise AssertionError("generated tables do not contain the Farna Control application row")


def test_packaged_manifest_loads_named_tuples_without_unproven_supported_rows() -> None:
    manifest = load_manifest()

    assert manifest.schema_version == 1
    names = {stack.id for stack in manifest.supported_stacks}
    assert "python-uv-pytest" in names
    assert "typescript-pnpm-vitest" in names
    for stack in manifest.supported_stacks:
        if stack.status != "supported":
            assert stack.pending_reason, f"{stack.id} must state why it is not supported"


def test_manifest_names_the_ci_cell_matrix_base_cell() -> None:
    manifest = load_manifest()
    base = manifest.ci_matrix.base_cell

    assert base.id == "beta-reference-stack-base"
    assert base.name == "Beta reference stack base end-to-end cell"
    assert base.stack == "python-uv-pytest"
    assert base.stack in {stack.id for stack in manifest.supported_stacks}
    assert base.packaging_shape == "Linux amd64, Docker Engine, Compose v2, one host, one runner"


@pytest.mark.parametrize(
    ("field", "message"),
    [
        ("id", "CI base cell must record an id"),
        ("name", "CI base cell must record a name"),
        ("packaging_shape", "CI base cell must record a packaging shape"),
        ("stack", "CI base cell must record a stack tuple id"),
    ],
)
def test_ci_base_cell_requires_identity_fields(field: str, message: str) -> None:
    data = _manifest_data()
    data["ci_matrix"]["base_cell"][field] = "  "

    with pytest.raises(VersionManifestError, match=message):
        validate_manifest_data(data)


def test_ci_base_cell_rejects_an_undeclared_stack() -> None:
    data = _manifest_data()
    data["ci_matrix"]["base_cell"]["stack"] = "rust-cargo"

    with pytest.raises(VersionManifestError, match="not a declared stack tuple id"):
        validate_manifest_data(data)


def test_generated_block_renders_the_ci_base_cell() -> None:
    rendered = render_generated_block(load_manifest())

    assert "### CI cell matrix base cell" in rendered
    assert "| Beta reference stack base end-to-end cell | beta-reference-stack-base | python-uv-pytest | Linux amd64, Docker Engine, Compose v2, one host, one runner |" in rendered


def test_manifest_declares_every_required_component_and_router() -> None:
    manifest = load_manifest()
    declared = {component.id for component in manifest.components} | {manifest.farna_router.id}
    components = {component.id: component for component in manifest.components}

    assert declared == REQUIRED_COMPONENT_IDS
    assert manifest.farna_router.id == "farna_router"
    if manifest.farna_router.digest is not None:
        assert manifest.farna_router.digest.startswith("sha256:")
    assert manifest.farna_router.wrapped_gateway_licence_url.startswith("https://")
    assert manifest.farna_router.wrapper_licence_url.startswith("https://")
    for component in manifest.components:
        assert component.licence_url.startswith("https://")
    for component_id in ("control_plane", "worker"):
        assert components[component_id].version is None
        assert components[component_id].version_source == "backend/pyproject.toml [project].version"


def test_load_manifest_file_reads_valid_manifest(tmp_path: Path) -> None:
    path = tmp_path / "manifest.yaml"
    path.write_text(MANIFEST_PATH.read_text(encoding="utf-8"), encoding="utf-8")

    manifest = load_manifest_file(path)

    assert manifest.schema_version == 1


def test_load_manifest_file_missing_fails(tmp_path: Path) -> None:
    with pytest.raises(VersionManifestError, match="cannot read version manifest"):
        load_manifest_file(tmp_path / "missing.yaml")


def test_load_manifest_file_malformed_yaml_fails(tmp_path: Path) -> None:
    path = tmp_path / "manifest.yaml"
    path.write_text("schema_version: [", encoding="utf-8")

    with pytest.raises(VersionManifestError, match="not valid YAML"):
        load_manifest_file(path)


def test_load_manifest_packaged_read_error_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(version_manifest, "__file__", str(Path("/nonexistent-version-manifest-dir") / "__init__.py"))

    with pytest.raises(VersionManifestError, match="cannot read version manifest"):
        load_manifest()


def test_validate_manifest_data_rejects_schema_mismatch() -> None:
    data = _manifest_data()
    data["schema_version"] = 2

    with pytest.raises(VersionManifestError, match="unsupported manifest schema_version"):
        validate_manifest_data(data)


def test_validate_manifest_data_rejects_schema_shape_error() -> None:
    with pytest.raises(VersionManifestError, match="does not match the schema"):
        validate_manifest_data({"schema_version": 1})


def test_validate_manifest_data_rejects_duplicate_stack_id() -> None:
    data = _manifest_data()
    data["supported_stacks"].append(copy.deepcopy(data["supported_stacks"][0]))

    with pytest.raises(VersionManifestError, match="stack tuple ids must be unique"):
        validate_manifest_data(data)


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        ({"id": "  "}, "stack id must not be blank"),
        ({"name": "  "}, "must record a name"),
    ],
)
def test_validate_manifest_data_rejects_blank_stack_identity(mutation: dict[str, str], message: str) -> None:
    data = _manifest_data()
    data["supported_stacks"][0].update(mutation)

    with pytest.raises(VersionManifestError, match=message):
        validate_manifest_data(data)


def test_validate_manifest_data_rejects_unknown_version_key() -> None:
    data = _manifest_data()
    data["supported_stacks"][0]["versions"]["runtime"] = "1.2.3"

    with pytest.raises(VersionManifestError, match="unknown version key"):
        validate_manifest_data(data)


@pytest.mark.parametrize("raw", ["latest", ">=3.12", "^3.12", "3.x", "3.12*", "  ", " 3.12.4 "])
def test_validate_manifest_data_rejects_non_exact_versions(raw: str) -> None:
    data = _manifest_data()
    data["supported_stacks"][0]["versions"]["language"] = raw

    with pytest.raises(VersionManifestError, match="is not an exact numeric version"):
        validate_manifest_data(data)


@pytest.mark.parametrize("key", TUPLE_VERSION_KEYS)
def test_supported_stack_requires_every_tuple_version(key: str) -> None:
    data = _manifest_data()
    stack = _promote_stack(data)
    stack["versions"][key] = None

    with pytest.raises(VersionManifestError, match=f"must record an exact {key} version"):
        validate_manifest_data(data)


def test_supported_stack_requires_every_tuple_version_key_present() -> None:
    data = _manifest_data()
    stack = _promote_stack(data)
    del stack["versions"]["lint"]

    with pytest.raises(VersionManifestError, match="must record an exact lint version"):
        validate_manifest_data(data)


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("support_window", None, "must record a support window"),
        ("repository_probe", " ", "must record the repository probe outcome"),
        ("declined_outcome", None, "must record the declined outcome"),
        ("proof_cell", None, "must record a passing proof cell"),
    ],
)
def test_supported_stack_requires_support_window_and_proof(field: str, value: str | None, message: str) -> None:
    data = _manifest_data()
    stack = _promote_stack(data)
    stack[field] = value

    with pytest.raises(VersionManifestError, match=message):
        validate_manifest_data(data)


def test_supported_stack_with_complete_tuple_is_accepted() -> None:
    data = _manifest_data()
    _promote_stack(data)

    manifest = validate_manifest_data(data)

    assert manifest.supported_stacks[0].status == "supported"


def test_not_supported_stack_requires_reason() -> None:
    data = _manifest_data()
    data["supported_stacks"][0]["pending_reason"] = None

    with pytest.raises(VersionManifestError, match="must state why it is not supported"):
        validate_manifest_data(data)


def test_manifest_rejects_duplicate_component_id() -> None:
    data = _manifest_data()
    data["components"].append(copy.deepcopy(data["components"][0]))

    with pytest.raises(VersionManifestError, match="component ids must be unique"):
        validate_manifest_data(data)


def test_manifest_rejects_missing_component_boundary() -> None:
    data = _manifest_data()
    data["components"] = [component for component in data["components"] if component["id"] != "runner_service"]

    with pytest.raises(VersionManifestError, match="missing required component boundary id"):
        validate_manifest_data(data)


def test_manifest_rejects_router_component_duplicate_of_router_block() -> None:
    data = _manifest_data()
    duplicate = copy.deepcopy(data["components"][0])
    duplicate["id"] = "farna_router"
    data["components"].append(duplicate)

    with pytest.raises(VersionManifestError, match="reserved for the bundled router block"):
        validate_manifest_data(data)


def test_manifest_rejects_unexpected_component_boundary() -> None:
    data = _manifest_data()
    extra = copy.deepcopy(data["components"][0])
    extra["id"] = "mystery_component"
    data["components"].append(extra)

    with pytest.raises(VersionManifestError, match="unexpected component boundary id"):
        validate_manifest_data(data)


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        ({"id": "  "}, "component id must not be blank"),
        ({"name": "  "}, "must record a name"),
        ({"licence": "  "}, "must record a licence"),
        ({"licence_url": "  "}, "must record a licence or notices link"),
        ({"licence_url": "javascript:alert(1)"}, "must be an https URL"),
        ({"licence_url": "https://example.com/a b"}, "must not contain whitespace"),
        ({"licence_url": "https://example.com\\evil.com"}, "must not contain a backslash"),
    ],
)
def test_component_requires_identity_and_licence(mutation: dict[str, str], message: str) -> None:
    data = _manifest_data()
    data["components"][0].update(mutation)

    with pytest.raises(VersionManifestError, match=message):
        validate_manifest_data(data)


def test_component_digest_must_be_well_formed() -> None:
    data = _manifest_data()
    data["components"][0]["digest"] = "sha256:1234"

    with pytest.raises(VersionManifestError, match="must be a sha256 digest"):
        validate_manifest_data(data)


def test_component_valid_digest_is_accepted() -> None:
    data = _manifest_data()
    data["components"][0]["digest"] = "sha256:" + "a" * 64

    manifest = validate_manifest_data(data)

    assert manifest.components[0].digest == "sha256:" + "a" * 64


def test_present_component_requires_version_source_or_digest() -> None:
    data = _manifest_data()
    data["components"][0]["version"] = None
    data["components"][0]["version_source"] = None
    data["components"][0]["digest"] = None

    with pytest.raises(VersionManifestError, match="must record a version, a version source or a digest"):
        validate_manifest_data(data)


def test_component_version_source_must_not_be_blank() -> None:
    data = _manifest_data()
    data["components"][0]["version_source"] = "  "

    with pytest.raises(VersionManifestError, match="version_source must not be blank"):
        validate_manifest_data(data)


def test_pending_component_requires_reason() -> None:
    data = _manifest_data()
    target = next(component for component in data["components"] if component["id"] == "runner_service")
    target["pending_reason"] = None

    with pytest.raises(VersionManifestError, match="pending component 'runner_service' must state why it is pending"):
        validate_manifest_data(data)


def test_router_id_must_be_farna_router() -> None:
    data = _manifest_data()
    data["farna_router"]["id"] = "router"

    with pytest.raises(VersionManifestError, match="must be 'farna_router'"):
        validate_manifest_data(data)


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        ({"name": "  "}, "bundled router must record a name"),
        ({"wrapped_gateway_licence": "  "}, "must record the wrapped gateway licence"),
        ({"wrapper_licence": "  "}, "must record the wrapper licence"),
        ({"wrapped_gateway_licence_url": "  "}, "bundled router wrapped gateway must record a licence or notices link"),
        ({"wrapper_licence_url": "http://example.com/licence"}, "bundled router wrapper licence link"),
    ],
)
def test_router_requires_name_and_licences(mutation: dict[str, str], message: str) -> None:
    data = _manifest_data()
    data["farna_router"].update(mutation)

    with pytest.raises(VersionManifestError, match=message):
        validate_manifest_data(data)


def test_router_digest_must_be_well_formed() -> None:
    data = _manifest_data()
    data["farna_router"]["digest"] = "sha256:not-hex"

    with pytest.raises(VersionManifestError, match="Farna Router digest"):
        validate_manifest_data(data)


def test_router_pending_requires_reason() -> None:
    data = _manifest_data()
    data["farna_router"]["pending_reason"] = None

    with pytest.raises(VersionManifestError, match="pending Farna Router must state why it is pending"):
        validate_manifest_data(data)


def test_router_present_requires_version_or_digest() -> None:
    data = _manifest_data()
    data["farna_router"]["status"] = "present"
    data["farna_router"]["version"] = None
    data["farna_router"]["digest"] = None

    with pytest.raises(VersionManifestError, match="Farna Router must record a version, a version source or a digest"):
        validate_manifest_data(data)


@pytest.mark.parametrize(
    ("field", "message"),
    [
        ("port", "must record a port"),
        ("adapter", "must record an adapter"),
        ("contract_version", "must record a contract version"),
    ],
)
def test_capability_manifest_requires_identity_fields(field: str, message: str) -> None:
    data = _manifest_data()
    entry = _capability()
    entry[field] = "  "
    data["capabilities"] = [entry]

    with pytest.raises(VersionManifestError, match=message):
        validate_manifest_data(data)


def test_supported_capability_manifest_requires_proof() -> None:
    data = _manifest_data()
    data["capabilities"] = [_capability(status="supported", proof=None, pending_reason=None)]

    with pytest.raises(VersionManifestError, match="supported capability manifest #1 must record a proof reference"):
        validate_manifest_data(data)


def test_supported_capability_manifest_rejects_pending_reason() -> None:
    data = _manifest_data()
    data["capabilities"] = [_capability(status="supported", proof="conformance case 1", pending_reason="stale reason")]

    with pytest.raises(VersionManifestError, match="supported capability manifest #1 must not record a pending reason"):
        validate_manifest_data(data)


def test_pending_capability_manifest_requires_reason() -> None:
    data = _manifest_data()
    data["capabilities"] = [_capability(status="pending", pending_reason=None)]

    with pytest.raises(VersionManifestError, match="pending capability manifest #1 must state why it is pending"):
        validate_manifest_data(data)


def test_pending_capability_manifest_rejects_proof() -> None:
    data = _manifest_data()
    data["capabilities"] = [_capability(status="pending", proof="stale proof", pending_reason="pending reason")]

    with pytest.raises(VersionManifestError, match="pending capability manifest #1 must not record a proof reference"):
        validate_manifest_data(data)


@pytest.mark.parametrize("field", REQUIRED_DELTA_FIELDS)
def test_capability_delta_requires_each_field(field: str) -> None:
    data = _manifest_data()
    delta = _delta()
    delta[field] = None
    data["capability_deltas"] = [delta]

    with pytest.raises(VersionManifestError, match=f"missing required field\\(s\\): {field}"):
        validate_manifest_data(data)


def test_capability_delta_requirement_must_be_required_or_optional() -> None:
    data = _manifest_data()
    delta = _delta()
    delta["requirement"] = "maybe"
    data["capability_deltas"] = [delta]

    with pytest.raises(VersionManifestError, match="must be 'required' or 'optional'"):
        validate_manifest_data(data)


def test_generated_block_renders_supported_pending_components_and_capabilities() -> None:
    data = _manifest_data()
    _promote_stack(data)
    pending_stack = data["supported_stacks"][1]
    pending_stack["status"] = "planned"
    _demote_stack_compatibility(data, pending_stack["id"], "deferred to a later milestone")
    pending_stack["versions"] = dict.fromkeys(TUPLE_VERSION_KEYS)
    pending_stack["support_window"] = None
    pending_stack["repository_probe"] = None
    pending_stack["declined_outcome"] = None
    pending_stack["proof_cell"] = None
    pending_stack["pending_reason"] = "deferred to a later milestone"
    data["components"][0]["digest"] = "sha256:" + "b" * 64
    data["components"][0]["note"] = "note with | pipe"
    data["components"][6]["pin_source"] = None
    data["components"][6]["note"] = None
    data["components"][6]["pending_reason"] = "sidecar pending"
    data["farna_router"]["status"] = "present"
    data["farna_router"]["version"] = "1.2.3"
    data["farna_router"]["digest"] = "sha256:" + "c" * 64
    data["capabilities"] = [
        _capability(status="supported", proof="conformance case 1", pending_reason=None),
        _capability(port="tracker", adapter="github", required=[], optional=[], status="pending"),
    ]
    data["capability_deltas"] = [_delta()]

    manifest = validate_manifest_data(data)
    rendered = render_generated_block(manifest)
    reference_section, _, remainder = rendered.partition("### Supported stack tuples")
    supported_section, _, remainder = remainder.partition("### Supported-stack tuple versions")
    tuple_section, _, remainder = remainder.partition("### Declared stack tuples not yet supported")
    declared_section, _, remainder = remainder.partition("### Proof cells")
    proof_section, _, remainder = remainder.partition("### Component inventory")
    components_section, _, remainder = remainder.partition("### Adapter capability manifests")
    capabilities_section, _, deltas_section = remainder.partition("### Capability deltas")

    assert "Beta reference stack" in reference_section
    assert "contract-reference:tracker" in reference_section
    assert "Python with uv and pytest" in supported_section
    assert "3.12.4" in tuple_section
    assert "beta-reference-stack-base" in tuple_section
    assert "TypeScript with pnpm and vitest" in declared_section
    assert "planned" in declared_section
    assert "| beta-reference-stack-base | base_end_to_end | python-uv-pytest | passed |" in proof_section
    assert "sha256:" + "b" * 64 in components_section
    assert "source: backend/pyproject.toml [project].version" in components_section
    assert "note with \\| pipe" in components_section
    assert "Farna Router gateway" in components_section
    assert "MIT (wrapped gateway); BUSL-1.1 (wrapper)" in components_section
    assert "https://github.com/farnalabs/farna-control/blob/main/LICENSE" in components_section
    assert "https://opensource.org/license/mit; https://github.com/farnalabs/farna-control/blob/main/LICENSE" in components_section
    assert "Enforcement sidecar" in components_section
    assert "| sidecar pending |" in components_section
    assert "conformance case 1" in capabilities_section
    assert "| tracker | github | 1.0 | - | - | pending | conformance proof not recorded yet |" in capabilities_section
    assert "| runtime | local_docker | workspace_exec | optional |" in deltas_section


def test_generated_block_renders_empty_states_and_all_supported_state() -> None:
    data = _manifest_data()
    for index, stack in enumerate(data["supported_stacks"]):
        stack["status"] = "not_yet_supported" if index == 0 else "planned"
        _demote_stack_compatibility(data, stack["id"], "not yet supported in this test")
        stack["versions"] = dict.fromkeys(TUPLE_VERSION_KEYS)
        stack["support_window"] = None
        stack["repository_probe"] = None
        stack["declined_outcome"] = None
        stack["proof_cell"] = None
        stack["pending_reason"] = "not yet supported"
    data["capabilities"] = []
    data["capability_deltas"] = []
    manifest = validate_manifest_data(data)
    rendered = render_generated_block(manifest)

    assert "No supported stack tuples are claimed yet." in rendered
    assert "No adapter capability manifests are declared yet." in rendered
    assert "No capability deltas are recorded yet." in rendered

    _promote_stack(data, 0)
    _promote_stack(data, 1)
    all_supported = validate_manifest_data(data)
    rendered_all = render_generated_block(all_supported)

    assert "Every declared stack tuple is supported." in rendered_all
    assert "No supported stack tuples are claimed yet." not in rendered_all


def _rename_typescript_stack(data: dict[str, Any], new_id: str) -> None:
    stack = data["supported_stacks"][1]
    old_id = stack["id"]
    stack["id"] = new_id
    for cell in data["proof_cells"]:
        if cell["id"] == stack["proof_cell"]:
            cell["stack"] = new_id
    for component in (*data["components"], data["farna_router"]):
        for declaration in component["compatibility"]:
            if declaration["stack_tuple"] == old_id:
                declaration["stack_tuple"] = new_id


def test_generated_tables_escape_pipes_in_stack_ids() -> None:
    data = _manifest_data()
    _rename_typescript_stack(data, "typescript|pnpm")
    manifest = validate_manifest_data(data)

    rendered = render_generated_block(manifest)

    assert "typescript\\|pnpm" in rendered


def test_generated_tables_escape_backslashes_before_pipes() -> None:
    data = _manifest_data()
    _rename_typescript_stack(data, "typescript\\|pnpm")
    manifest = validate_manifest_data(data)

    rendered = render_generated_block(manifest)

    expected = "typescript" + "\\\\" + "\\|" + "pnpm"
    assert expected in rendered


def test_extract_generated_block_reports_marker_errors() -> None:
    with pytest.raises(VersionManifestError, match="expected exactly one"):
        extract_generated_block("no markers here")
    with pytest.raises(VersionManifestError, match="expected exactly one"):
        extract_generated_block(f"{GENERATED_BEGIN}\n{GENERATED_BEGIN}\n{GENERATED_END}")
    with pytest.raises(VersionManifestError, match="expected exactly one"):
        extract_generated_block(f"{GENERATED_BEGIN}\n{GENERATED_END}\n{GENERATED_END}")
    with pytest.raises(VersionManifestError, match="must appear after"):
        extract_generated_block(f"{GENERATED_END}\n{GENERATED_BEGIN}")


def test_generated_block_problems_accepts_current_render_and_flags_hand_edit() -> None:
    manifest = load_manifest()
    docs_text = "intro\n\n" + render_generated_block(manifest) + "\n\noutro\n"

    assert not generated_block_problems(docs_text, manifest)
    hand_edited = _hand_edit_component_row(docs_text)
    problems = generated_block_problems(hand_edited, manifest)
    assert len(problems) == 1
    assert "out of date with the version manifest" in problems[0]


def test_generated_block_problems_flags_missing_marker() -> None:
    manifest = load_manifest()

    problems = generated_block_problems("no generated block", manifest)

    assert len(problems) == 1
    assert "expected exactly one" in problems[0]


def test_apply_generated_block_replaces_only_the_block() -> None:
    manifest = load_manifest()
    stale = f"intro\n\n{GENERATED_BEGIN}\nstale\n{GENERATED_END}\n\noutro\n"

    updated = apply_generated_block(stale, manifest)
    again = apply_generated_block(updated, manifest)

    assert updated.startswith("intro\n\n")
    assert updated.endswith("\n\noutro\n")
    assert "stale" not in updated
    assert again == updated


def test_generator_check_document_passes_on_committed_docs() -> None:
    manifest = load_manifest()

    assert not GENERATOR.check_document(DOCS_PATH, manifest)


def test_generator_main_passes_on_real_tree_and_fails_on_hand_edit(tmp_path: Path) -> None:
    assert GENERATOR.main([]) == 0

    text = DOCS_PATH.read_text(encoding="utf-8")
    edited = _hand_edit_component_row(text)
    edited_path = tmp_path / "version-manifest.md"
    edited_path.write_text(edited, encoding="utf-8")

    assert GENERATOR.main(["--docs", str(edited_path)]) == 1
    assert GENERATOR.main(["--write", "--docs", str(edited_path)]) == 0
    assert GENERATOR.main(["--docs", str(edited_path)]) == 0


def test_generator_main_reports_unreadable_docs_and_missing_markers(tmp_path: Path) -> None:
    assert GENERATOR.main(["--docs", str(tmp_path / "missing.md")]) == 1
    bad_docs = tmp_path / "bad.md"
    bad_docs.write_text("no markers", encoding="utf-8")
    assert GENERATOR.main(["--docs", str(bad_docs)]) == 1
    assert GENERATOR.main(["--write", "--docs", str(bad_docs)]) == 1
    assert GENERATOR.main(["--write", "--docs", str(tmp_path / "missing.md")]) == 1


def test_generator_main_reports_invalid_manifest(tmp_path: Path) -> None:
    bad = tmp_path / "manifest.yaml"
    bad.write_text("schema_version: 2\n", encoding="utf-8")

    assert GENERATOR.main(["--manifest", str(bad), "--docs", str(DOCS_PATH)]) == 1


def test_generator_write_document_reports_write_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    manifest = load_manifest()
    docs = tmp_path / "version-manifest.md"
    docs.write_text(render_generated_block(manifest), encoding="utf-8")

    def _raise(self: Path, data: str, encoding: str | None = None) -> int:
        raise OSError("disk full")

    monkeypatch.setattr(Path, "write_text", _raise)

    problems = GENERATOR.write_document(docs, manifest)

    assert len(problems) == 1
    assert "cannot write" in problems[0]


def test_manifest_names_beta_proof_tracker_and_source_host_bindings() -> None:
    manifest = load_manifest()
    bindings = {binding.port: binding for binding in manifest.bindings if binding.role == "beta_proof"}
    assert set(bindings) == {"tracker", "source_host", "rules_projection"}
    assert bindings["tracker"].adapter == "linear"
    assert bindings["tracker"].role == "beta_proof"
    assert bindings["tracker"].contract_version == "1.0"
    assert bindings["source_host"].adapter == "github"
    assert bindings["source_host"].role == "beta_proof"
    assert bindings["source_host"].contract_version == "1.0"
    assert bindings["rules_projection"].adapter == "python-workspace-rules"
    assert bindings["rules_projection"].role == "beta_proof"
    assert bindings["rules_projection"].contract_version == "1.0"
    capabilities = {(entry.port, entry.adapter): entry for entry in manifest.capabilities}
    assert capabilities[("tracker", "linear")].status == "supported"
    assert capabilities[("source_host", "github")].status == "supported"
    assert capabilities[("rules_projection", "python-workspace-rules")].status == "supported"
    assert capabilities[("rules_projection", "python-workspace-rules")].required == (
        "rules.compile",
        "rules.digest.pin",
        "rules.drift.detect",
        "rules.project",
    )
    assert not capabilities[("rules_projection", "python-workspace-rules")].optional


def test_manifest_names_additional_tracker_and_source_host_bindings() -> None:
    manifest = load_manifest()
    additional = {(binding.port, binding.adapter): binding for binding in manifest.bindings if binding.role == "additional_named"}
    assert set(additional) == {
        ("tracker", "jira"),
        ("source_host", "gitlab"),
        ("agent_runtime", "local-process-runtime"),
        ("model_endpoint", "loopback-http-model-endpoint"),
    }
    assert additional[("tracker", "jira")].contract_version == "1.0"
    assert additional[("source_host", "gitlab")].contract_version == "1.0"
    assert additional[("agent_runtime", "local-process-runtime")].contract_version == "1.0"
    assert additional[("model_endpoint", "loopback-http-model-endpoint")].contract_version == "1.0"
    capabilities = {(entry.port, entry.adapter): entry for entry in manifest.capabilities}
    assert capabilities[("tracker", "jira")].status == "supported"
    assert capabilities[("tracker", "jira")].proof.startswith("conformance-kit:tracker:sha256:")
    assert capabilities[("source_host", "gitlab")].status == "supported"
    assert capabilities[("source_host", "gitlab")].proof.startswith("conformance-kit:source_host:sha256:")
    assert capabilities[("agent_runtime", "local-process-runtime")].status == "supported"
    assert capabilities[("agent_runtime", "local-process-runtime")].proof.startswith("conformance-kit:agent_runtime:sha256:")
    assert capabilities[("model_endpoint", "loopback-http-model-endpoint")].status == "supported"
    assert capabilities[("model_endpoint", "loopback-http-model-endpoint")].proof.startswith("conformance-kit:model_endpoint:sha256:")


def test_manifest_records_both_second_bindings_with_matching_adapter_manifests() -> None:
    from farna.composition_root.agent_runtime import build_agent_runtime_adapter
    from farna.composition_root.model_endpoint import build_model_endpoint_adapter

    manifest = load_manifest()
    bindings = {(binding.port, binding.adapter): binding for binding in manifest.bindings if binding.role == "additional_named"}
    capabilities = {(entry.port, entry.adapter): entry for entry in manifest.capabilities}
    adapters = {
        ("agent_runtime", "local-process-runtime"): build_agent_runtime_adapter(),
        ("model_endpoint", "loopback-http-model-endpoint"): build_model_endpoint_adapter("http://127.0.0.1:1"),
    }
    for key, adapter in adapters.items():
        port, adapter_identifier = key
        assert key in bindings
        adapter_manifest = adapter.manifest()
        assert adapter_manifest.adapter.identifier == adapter_identifier
        capability = capabilities[key]
        assert capability.status == "supported"
        assert capability.required == tuple(sorted(adapter_manifest.required_capabilities))
        assert capability.proof == f"conformance-kit:{port}:{adapter_manifest.adapter.digest}:{adapter_manifest.contract_version}"


def test_manifest_requires_beta_proof_tracker_and_source_host_bindings() -> None:
    data = _manifest_data()
    data["bindings"] = [binding for binding in data["bindings"] if binding["port"] != "source_host"]

    with pytest.raises(VersionManifestError, match="must name the Beta proof binding"):
        validate_manifest_data(data)


def test_manifest_requires_beta_proof_rules_projection_binding() -> None:
    data = _manifest_data()
    data["bindings"] = [binding for binding in data["bindings"] if binding["port"] != "rules_projection"]

    with pytest.raises(VersionManifestError, match="rules_projection"):
        validate_manifest_data(data)


def test_binding_validation_rejects_blank_unknown_duplicate_and_unmatched_entries() -> None:
    data = _manifest_data()
    data["bindings"][0]["port"] = " "
    with pytest.raises(VersionManifestError, match="must record a port"):
        validate_manifest_data(data)

    data = _manifest_data()
    data["bindings"][0]["adapter"] = " "
    with pytest.raises(VersionManifestError, match="must record an adapter"):
        validate_manifest_data(data)

    data = _manifest_data()
    data["bindings"][0]["contract_version"] = " "
    with pytest.raises(VersionManifestError, match="must record a contract version"):
        validate_manifest_data(data)

    data = _manifest_data()
    data["bindings"][0]["port"] = "mystery_port"
    with pytest.raises(VersionManifestError, match="names unknown port"):
        validate_manifest_data(data)

    data = _manifest_data()
    data["bindings"].append(dict(data["bindings"][0]))
    with pytest.raises(VersionManifestError, match="duplicates a binding"):
        validate_manifest_data(data)


def test_binding_validation_rejects_duplicate_beta_proof_binding_for_one_port() -> None:
    data = _manifest_data()
    data["bindings"].append(
        {
            "port": "tracker",
            "adapter": "other",
            "role": "beta_proof",
            "contract_version": "1.0",
        },
    )
    with pytest.raises(VersionManifestError, match="duplicates a Beta proof binding"):
        validate_manifest_data(data)


def test_generated_block_renders_beta_proof_bindings_and_capability_delta() -> None:
    manifest = load_manifest()
    rendered = render_generated_block(manifest)

    assert "### Named bindings" in rendered
    assert "| beta_proof | tracker | linear | 1.0 |" in rendered
    assert "| additional_named | tracker | jira | 1.0 |" in rendered
    assert "| beta_proof | source_host | github | 1.0 |" in rendered
    assert "| additional_named | source_host | gitlab | 1.0 |" in rendered
    assert "| beta_proof | rules_projection | python-workspace-rules | 1.0 |" in rendered
    assert "| additional_named | agent_runtime | local-process-runtime | 1.0 |" in rendered
    assert "| additional_named | model_endpoint | loopback-http-model-endpoint | 1.0 |" in rendered
    assert "| tracker | linear | work_item.list | optional |" in rendered
    assert "conformance-kit:tracker:" in rendered
    assert "conformance-kit:source_host:" in rendered
    assert "conformance-kit:rules_projection:" in rendered
    assert "conformance-kit:agent_runtime:" in rendered
    assert "conformance-kit:model_endpoint:" in rendered


def _write_manifest(data: dict[str, Any], tmp_path: Path) -> Path:
    path = tmp_path / "manifest.yaml"
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


def test_packaged_manifest_declares_reference_stack_for_every_closed_port() -> None:
    manifest = load_manifest()
    reference = manifest.reference_stack

    assert reference.id == "beta-reference-stack"
    assert reference.name == "Beta reference stack"
    assert reference.version == "1.0.0"
    assert reference.stack_tuple == "python-uv-pytest"
    assert [binding.port for binding in reference.bindings] == [port.value for port in registered_ports()]
    for binding in reference.bindings:
        assert binding.adapter == f"contract-reference:{binding.port}"


@pytest.mark.parametrize(
    ("case", "message"),
    [
        ("missing_port", "is missing binding"),
        ("duplicate_port", "more than once"),
        ("unknown_port", "is not a closed port"),
        ("blank_adapter", "must record an adapter"),
        ("undeclared_stack_tuple", "is not a declared stack tuple id"),
        ("non_exact_version", "is not an exact numeric version"),
    ],
)
def test_reference_stack_validation_rejects_incomplete_or_invalid_bindings(case: str, message: str) -> None:
    data = _manifest_data()
    reference = data["reference_stack"]
    if case == "missing_port":
        reference["bindings"] = reference["bindings"][1:]
    elif case == "duplicate_port":
        reference["bindings"].append(copy.deepcopy(reference["bindings"][0]))
    elif case == "unknown_port":
        reference["bindings"][0]["port"] = "mystery_port"
    elif case == "blank_adapter":
        reference["bindings"][0]["adapter"] = "  "
    elif case == "undeclared_stack_tuple":
        reference["stack_tuple"] = "rust-cargo"
    elif case == "non_exact_version":
        reference["version"] = "latest"
    else:
        raise AssertionError(case)

    with pytest.raises(VersionManifestError, match=message):
        validate_manifest_data(data)


def test_supported_stack_with_not_run_proof_cell_fails_validation() -> None:
    data = _manifest_data()
    _promote_stack(data)
    proof = next(cell for cell in data["proof_cells"] if cell["id"] == data["supported_stacks"][0]["proof_cell"])
    proof["status"] = "not_run"
    proof["evidence"] = None
    proof["note"] = "proof execution has not run"

    with pytest.raises(VersionManifestError, match="not a passing proof cell"):
        validate_manifest_data(data)


def test_supported_stack_without_proof_cell_fails_validation() -> None:
    data = _manifest_data()
    _promote_stack(data)
    data["supported_stacks"][0]["proof_cell"] = None

    with pytest.raises(VersionManifestError, match="must record a passing proof cell"):
        validate_manifest_data(data)


def test_supported_stack_proof_cell_from_another_stack_fails_validation() -> None:
    data = _manifest_data()
    _promote_stack(data)
    proof = next(cell for cell in data["proof_cells"] if cell["id"] == data["supported_stacks"][0]["proof_cell"])
    proof["stack"] = "typescript-pnpm-vitest"

    with pytest.raises(VersionManifestError, match="belongs to stack"):
        validate_manifest_data(data)


def test_passed_proof_cell_requires_evidence() -> None:
    data = _manifest_data()
    cell = data["proof_cells"][0]
    cell["status"] = "passed"
    cell["evidence"] = None

    with pytest.raises(VersionManifestError, match=r"passed proof cell .* must record evidence"):
        validate_manifest_data(data)


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("note", None, "must state why no passing proof is recorded"),
        ("evidence", "stale evidence", "must not record evidence"),
    ],
)
def test_not_run_proof_cell_requires_note_and_rejects_evidence(field: str, value: str | None, message: str) -> None:
    data = _manifest_data()
    cell = data["proof_cells"][0]
    cell["status"] = "not_run"
    cell[field] = value

    with pytest.raises(VersionManifestError, match=message):
        validate_manifest_data(data)


def test_proof_cell_ids_must_be_unique() -> None:
    data = _manifest_data()
    data["proof_cells"].append(copy.deepcopy(data["proof_cells"][0]))

    with pytest.raises(VersionManifestError, match="proof cell ids must be unique"):
        validate_manifest_data(data)


def test_generated_block_renders_reference_stack_bindings_for_every_closed_port() -> None:
    rendered = render_generated_block(load_manifest())
    reference_section = rendered.split("### Supported stack tuples", maxsplit=1)[0]

    assert "### Reference stack bindings" in reference_section
    assert "The `beta-reference-stack` reference stack (version `1.0.0`)" in reference_section
    for port in registered_ports():
        row = f"| Beta reference stack | 1.0.0 | python-uv-pytest | {port.value} | contract-reference:{port.value} | 1.0 | 1.0 |"
        assert row in reference_section
    assert "| conformance_kit:1.0:sha256:" in reference_section
    assert ":passed |" in reference_section


def test_generated_block_reserves_supported_tables_for_passing_proof_cells() -> None:
    data = _manifest_data()
    data["supported_stacks"][0]["status"] = "not_yet_supported"
    data["supported_stacks"][0]["pending_reason"] = "proof not recorded yet"
    data["supported_stacks"][1]["status"] = "planned"
    data["supported_stacks"][1]["pending_reason"] = "not promoted in this case"
    _demote_stack_compatibility(data, data["supported_stacks"][0]["id"], "proof not recorded yet")
    _demote_stack_compatibility(data, data["supported_stacks"][1]["id"], "not promoted in this case")
    unproven = render_generated_block(validate_manifest_data(data))
    unproven_supported, _, unproven_remainder = unproven.partition("### Supported-stack tuple versions")
    unproven_tuple = unproven_remainder.split("### Declared stack tuples not yet supported", maxsplit=1)[0]

    assert "No supported stack tuples are claimed yet." in unproven_supported
    assert "No supported-stack tuple versions are recorded yet." in unproven_tuple

    _promote_stack(data)
    proven = render_generated_block(validate_manifest_data(data))
    proven_supported, _, proven_remainder = proven.partition("### Supported-stack tuple versions")
    proven_tuple = proven_remainder.split("### Declared stack tuples not yet supported", maxsplit=1)[0]

    assert "| Python with uv and pytest | python-uv-pytest | Beta |" in proven_supported
    assert "| Python with uv and pytest | python-uv-pytest | 3.12.4 | 0.11.13 | 0.11.13 | 9.1.1 | 0.17.7 |" in proven_tuple
    assert "beta-reference-stack-base" in proven_tuple
    assert "typescript-pnpm-vitest" not in proven_supported
    assert "typescript-pnpm-vitest" not in proven_tuple


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        ("missing_version", "must record an exact language version"),
        ("floating_version", "is not an exact numeric version"),
        ("missing_support_window", "must record a support window"),
        ("unproven_proof_cell", "not a passing proof cell"),
    ],
)
def test_generator_fails_generation_when_supported_tuple_lacks_required_evidence(tmp_path: Path, mutation: str, message: str) -> None:
    data = _manifest_data()
    _promote_stack(data)
    stack = data["supported_stacks"][0]
    if mutation == "missing_version":
        stack["versions"]["language"] = None
    elif mutation == "floating_version":
        stack["versions"]["language"] = "latest"
    elif mutation == "missing_support_window":
        stack["support_window"] = None
    elif mutation == "unproven_proof_cell":
        proof = next(cell for cell in data["proof_cells"] if cell["id"] == stack["proof_cell"])
        proof["status"] = "not_run"
        proof["evidence"] = None
        proof["note"] = "proof execution has not run"
    else:
        raise AssertionError(mutation)
    manifest_path = _write_manifest(data, tmp_path)

    with pytest.raises(VersionManifestError, match=message):
        validate_manifest_data(data)
    assert GENERATOR.main(["--manifest", str(manifest_path), "--docs", str(DOCS_PATH)]) == 1


def test_generator_fails_when_reference_stack_adapter_mismatches_its_adapter_manifest(tmp_path: Path) -> None:
    data = _manifest_data()
    data["reference_stack"]["bindings"][0]["adapter"] = "contract-reference:not_the_adapter"
    manifest_path = _write_manifest(data, tmp_path)

    assert GENERATOR.main(["--manifest", str(manifest_path), "--docs", str(DOCS_PATH)]) == 1


def test_python_tuple_versions_match_repository_pins() -> None:
    import tomllib

    manifest = load_manifest()
    stack = next(candidate for candidate in manifest.supported_stacks if candidate.id == "python-uv-pytest")

    assert stack.versions["language"] == (REPO_ROOT / ".python-version").read_text(encoding="utf-8").strip()
    dockerfile = (REPO_ROOT / "backend" / "Dockerfile").read_text(encoding="utf-8")
    assert f"uv=={stack.versions['toolchain']}" in dockerfile
    assert stack.versions["package_manager"] == stack.versions["toolchain"]
    lock = tomllib.loads((REPO_ROOT / "backend" / "uv.lock").read_text(encoding="utf-8"))
    locked = {package["name"]: package["version"] for package in lock["package"]}
    assert stack.versions["test"] == locked["pytest"]
    assert stack.versions["lint"] == locked["ruff"]
    assert stack.support_window is not None
    assert "3.12" in stack.support_window
    assert "3.14" in stack.support_window


def test_typescript_tuple_versions_match_repository_pins() -> None:
    manifest = load_manifest()
    stack = next(candidate for candidate in manifest.supported_stacks if candidate.id == "typescript-pnpm-vitest")
    package_json = json.loads((REPO_ROOT / "frontend" / "package.json").read_text(encoding="utf-8"))
    package_manager = package_json["packageManager"]
    lock_documents = list(yaml.safe_load_all((REPO_ROOT / "frontend" / "pnpm-lock.yaml").read_text(encoding="utf-8")))
    lock = next(document for document in lock_documents if isinstance(document, dict) and "settings" in document)
    dev_dependencies = lock["importers"]["."]["devDependencies"]

    assert package_manager == "pnpm@12.31.0"
    assert stack.versions["toolchain"] == package_manager.split("@", maxsplit=1)[1]
    assert stack.versions["package_manager"] == package_manager.split("@", maxsplit=1)[1]
    assert stack.versions["language"] == str(dev_dependencies["typescript"]["version"]).rsplit("@", maxsplit=1)[-1]
    assert stack.versions["test"] == str(dev_dependencies["vitest"]["version"]).split("(", maxsplit=1)[0]
    assert stack.versions["lint"] == str(dev_dependencies["eslint"]["version"]).split("(", maxsplit=1)[0]
    assert stack.support_window is not None
    assert "Node 26" in stack.support_window
    assert stack.proof_cell == "typescript-pnpm-vitest-base"


def test_supported_stack_rows_requires_a_passing_proof_cell() -> None:
    manifest = load_manifest()
    rows = GENERATOR.supported_stack_rows(manifest)
    assert [stack.id for stack, _ in rows] == ["typescript-pnpm-vitest"]
    assert rows[0][1].status == "passed"

    data = _manifest_data()
    _promote_stack(data)
    supported = validate_manifest_data(data)
    rows_after = GENERATOR.supported_stack_rows(supported)

    assert [stack.id for stack, _ in rows_after] == ["python-uv-pytest", "typescript-pnpm-vitest"]
    assert all(proof.status == "passed" for _, proof in rows_after)


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("id", "  ", "reference stack must record an id"),
        ("name", "  ", "reference stack must record a name"),
        ("version", "  ", "reference stack must record a version"),
        ("stack_tuple", "  ", "reference stack must record a stack tuple id"),
    ],
)
def test_reference_stack_identity_fields_are_required(field: str, value: str, message: str) -> None:
    data = _manifest_data()
    data["reference_stack"][field] = value

    with pytest.raises(VersionManifestError, match=message):
        validate_manifest_data(data)


def test_reference_stack_requires_at_least_one_binding() -> None:
    data = _manifest_data()
    data["reference_stack"]["bindings"] = []

    with pytest.raises(VersionManifestError, match="must bind every closed port"):
        validate_manifest_data(data)


def test_reference_stack_binding_requires_a_port() -> None:
    data = _manifest_data()
    data["reference_stack"]["bindings"][0]["port"] = "  "

    with pytest.raises(VersionManifestError, match="reference stack binding must record a port"):
        validate_manifest_data(data)


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("id", "  ", "proof cell #1 must record an id"),
        ("stack", "  ", "must record a stack tuple id"),
        ("stack", "rust-cargo", "is not a declared stack tuple id"),
    ],
)
def test_proof_cell_identity_and_stack_reference_are_validated(field: str, value: str, message: str) -> None:
    data = _manifest_data()
    data["proof_cells"][0][field] = value

    with pytest.raises(VersionManifestError, match=message):
        validate_manifest_data(data)


def test_not_supported_stack_rejects_an_unknown_proof_cell() -> None:
    data = _manifest_data()
    data["supported_stacks"][0]["proof_cell"] = "missing-proof-cell"

    with pytest.raises(VersionManifestError, match="references unknown proof cell"):
        validate_manifest_data(data)


def test_not_supported_stack_rejects_a_proof_cell_from_another_stack() -> None:
    data = _manifest_data()
    data["proof_cells"][0]["stack"] = "typescript-pnpm-vitest"

    with pytest.raises(VersionManifestError, match=r"proof cell .* belongs to stack 'typescript-pnpm-vitest'"):
        validate_manifest_data(data)


def test_generated_block_reports_an_adapter_manifest_mismatch_as_a_drift_problem() -> None:
    data = _manifest_data()
    data["reference_stack"]["bindings"][0]["adapter"] = "contract-reference:not_the_adapter"
    manifest = validate_manifest_data(data)
    docs_text = DOCS_PATH.read_text(encoding="utf-8")

    problems = GENERATOR.generated_block_problems(docs_text, manifest)

    assert len(problems) == 1
    assert "declares adapter 'contract-reference:not_the_adapter'" in problems[0]


def test_tuple_table_fails_directly_when_a_constructed_manifest_lacks_a_version_or_window() -> None:
    data = _manifest_data()
    _promote_stack(data)
    data["supported_stacks"][0]["versions"]["language"] = None
    manifest_without_version = version_manifest.VersionManifest.model_validate(data)

    with pytest.raises(VersionManifestError, match="is missing exact version"):
        GENERATOR._render_supported_tuple_table(manifest_without_version)

    _promote_stack(data)
    data["supported_stacks"][0]["support_window"] = None
    manifest_without_window = version_manifest.VersionManifest.model_validate(data)

    with pytest.raises(VersionManifestError, match="must record a support window"):
        GENERATOR._render_supported_tuple_table(manifest_without_window)


def test_supported_stack_rows_rejects_a_constructed_unproven_supported_stack() -> None:
    data = _manifest_data()
    _promote_stack(data)
    data["supported_stacks"][0]["status"] = "supported"
    data["proof_cells"][0]["status"] = "not_run"
    data["proof_cells"][0]["evidence"] = None
    data["proof_cells"][0]["note"] = "not run yet"
    manifest = version_manifest.VersionManifest.model_validate(data)

    with pytest.raises(VersionManifestError, match="has no passing proof cell"):
        GENERATOR.supported_stack_rows(manifest)


def test_supported_stack_rows_rejects_each_missing_required_evidence_field() -> None:
    for key in TUPLE_VERSION_KEYS:
        data = _manifest_data()
        _promote_stack(data)
        data["supported_stacks"][0]["versions"][key] = None
        manifest = version_manifest.VersionManifest.model_validate(data)
        with pytest.raises(VersionManifestError, match="is missing exact version"):
            GENERATOR.supported_stack_rows(manifest)

    for field, message in (
        ("support_window", "must record a support window"),
        ("repository_probe", "must record the repository probe outcome"),
        ("declined_outcome", "must record the declined outcome"),
    ):
        data = _manifest_data()
        _promote_stack(data)
        data["supported_stacks"][0][field] = "  "
        manifest = version_manifest.VersionManifest.model_validate(data)
        with pytest.raises(VersionManifestError, match=message):
            GENERATOR.supported_stack_rows(manifest)

    data = _manifest_data()
    _promote_stack(data)
    data["supported_stacks"][0]["proof_cell"] = None
    manifest = version_manifest.VersionManifest.model_validate(data)
    with pytest.raises(VersionManifestError, match="must record a passing proof cell"):
        GENERATOR.supported_stack_rows(manifest)

    data = _manifest_data()
    _promote_stack(data)
    data["supported_stacks"][0]["versions"]["language"] = "latest"
    manifest = version_manifest.VersionManifest.model_validate(data)
    with pytest.raises(VersionManifestError, match="is not an exact numeric version"):
        GENERATOR.supported_stack_rows(manifest)


def _append_supported_stack(
    data: dict[str, Any],
    *,
    stack_id: str = "fake-stack",
    proof_cell_id: str = "fake-stack-base",
    evidence: str = "verified by test_fake_stack_end_to_end",
    demote_existing: bool = True,
) -> None:
    if demote_existing:
        for existing in data["supported_stacks"]:
            if existing["status"] == "supported":
                existing["status"] = "not_yet_supported"
                existing["pending_reason"] = "not under test"
                _demote_stack_compatibility(data, existing["id"], "not under test")
    data["supported_stacks"].append(
        {
            "id": stack_id,
            "name": "Fake supported stack",
            "milestone": "v1",
            "status": "supported",
            "versions": dict.fromkeys(TUPLE_VERSION_KEYS, "1.2.3"),
            "support_window": "Version 1.2 through 1.x",
            "repository_probe": "Pass: the fake probe discovers commands with provenance",
            "declined_outcome": "Decline with a named reason shown in the wizard",
            "proof_cell": proof_cell_id,
            "pending_reason": None,
        },
    )
    for component in (*data["components"], data["farna_router"]):
        component.setdefault("compatibility", []).append(
            {
                "stack_tuple": stack_id,
                "status": "compatible",
                "versions": ["1.2.3"],
            },
        )
    data["proof_cells"].append(
        {
            "id": proof_cell_id,
            "kind": "base_end_to_end",
            "stack": stack_id,
            "status": "passed",
            "evidence": evidence,
            "note": None,
        },
    )


def test_supported_stack_e2e_test_gate_requires_dedicated_cited_non_skipped_test(tmp_path: Path) -> None:
    data = _manifest_data()
    _append_supported_stack(data)
    manifest = validate_manifest_data(data)

    assert GENERATOR.supported_stack_e2e_test_problems(manifest, tests_root=tmp_path)

    test_file = tmp_path / "test_fake_stack.py"
    test_file.write_text(
        "def test_fake_stack_end_to_end() -> None:\n    stack = 'fake-stack'\n    assert stack == 'fake-stack'\n",
        encoding="utf-8",
    )
    assert not GENERATOR.supported_stack_e2e_test_problems(manifest, tests_root=tmp_path)

    test_file.write_text(
        "import pytest\n\n\n@pytest.mark.skip(reason='not run')\ndef test_fake_stack_end_to_end() -> None:\n    stack = 'fake-stack'\n    assert stack == 'fake-stack'\n",
        encoding="utf-8",
    )
    assert GENERATOR.supported_stack_e2e_test_problems(manifest, tests_root=tmp_path)

    test_file.write_text(
        "def test_fake_stack_end_to_end() -> None:\n    stack = 'fake-stack'\n    assert stack == 'fake-stack'\n",
        encoding="utf-8",
    )
    uncited = _manifest_data()
    _append_supported_stack(uncited, evidence="recorded passing base end-to-end cell")
    assert GENERATOR.supported_stack_e2e_test_problems(validate_manifest_data(uncited), tests_root=tmp_path)


def test_supported_stack_e2e_test_gate_passes_on_committed_manifest() -> None:
    manifest = load_manifest()

    assert not GENERATOR.supported_stack_e2e_test_problems(manifest)


def test_generator_main_rejects_supported_stack_without_end_to_end_test(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    data = _manifest_data()
    _append_supported_stack(data)
    manifest = validate_manifest_data(data)
    assert GENERATOR.supported_stack_e2e_test_problems(manifest)
    manifest_path = _write_manifest(data, tmp_path)
    docs_path = tmp_path / "version-manifest.md"
    docs_path.write_text(render_generated_block(manifest), encoding="utf-8")
    assert not GENERATOR.check_document(docs_path, manifest)

    assert GENERATOR.main(["--manifest", str(manifest_path), "--docs", str(docs_path)]) == 1

    captured = capsys.readouterr()
    assert "supported stack 'fake-stack'" in captured.err
    assert "no dedicated module-level end-to-end test" in captured.err
    assert "out of date" not in captured.err


def test_generator_main_accepts_supported_stack_with_matching_docs_and_end_to_end_test(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = _manifest_data()
    _append_supported_stack(data)
    manifest = validate_manifest_data(data)
    manifest_path = _write_manifest(data, tmp_path)
    docs_path = tmp_path / "version-manifest.md"
    docs_path.write_text(render_generated_block(manifest), encoding="utf-8")
    _write_test_module(
        tmp_path,
        """
        def test_fake_stack_end_to_end() -> None:
            stack = "fake-stack"
            assert stack == "fake-stack"
        """,
    )
    monkeypatch.setattr(GENERATOR, "TESTS_ROOT", tmp_path)

    assert GENERATOR.main(["--manifest", str(manifest_path), "--docs", str(docs_path)]) == 0


def _e2e_manifest(evidence: str = "verified by test_fake_stack_end_to_end") -> version_manifest.VersionManifest:
    data = _manifest_data()
    _append_supported_stack(data, evidence=evidence)
    return validate_manifest_data(data)


def _write_test_module(tmp_path: Path, source: str, name: str = "test_fake_stack.py") -> Path:
    path = tmp_path / name
    path.write_text(textwrap.dedent(source).lstrip("\n"), encoding="utf-8")
    return path


_SKIPPED_E2E_SOURCES: tuple[tuple[str, str], ...] = (
    (
        "decorator_skip",
        """
        import pytest

        @pytest.mark.skip(reason="later")
        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "decorator_skipif",
        """
        import pytest

        @pytest.mark.skipif(True, reason="later")
        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "decorator_bare_skip",
        """
        import pytest

        @pytest.mark.skip
        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "decorator_xfail",
        """
        import pytest

        @pytest.mark.xfail(reason="later")
        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "direct_import_skip_alias",
        """
        from pytest import skip as _skip_case

        @_skip_case(reason="later")
        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "unittest_decorator_skip",
        """
        import unittest

        @unittest.skip("later")
        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "module_pytestmark_skip",
        """
        import pytest

        pytestmark = pytest.mark.skip(reason="later")

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "module_pytestmark_list_skipif",
        """
        import pytest

        pytestmark = [pytest.mark.skipif(True, reason="later")]

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "module_pytestmark_attribute",
        """
        import pytest

        pytestmark = pytest.mark.skip

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "module_pytestmark_augassign",
        """
        import pytest

        pytestmark = []

        pytestmark += [pytest.mark.skip(reason="later")]

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "runtime_pytest_skip",
        """
        import pytest

        def test_fake_stack_end_to_end() -> None:
            pytest.skip("later")
            assert 1 == 1
        """,
    ),
    (
        "runtime_pytest_xfail",
        """
        import pytest

        def test_fake_stack_end_to_end() -> None:
            pytest.xfail("later")
            assert 1 == 1
        """,
    ),
    (
        "runtime_importorskip_in_body",
        """
        import pytest

        def test_fake_stack_end_to_end() -> None:
            pytest.importorskip("some_missing_dependency")
            assert 1 == 1
        """,
    ),
    (
        "module_level_importorskip",
        """
        import pytest

        pytest.importorskip("some_missing_dependency")

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "module_level_pytest_skip_allow_module_level",
        """
        import pytest

        pytest.skip("later", allow_module_level=True)

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "module_level_raised_skiptest",
        """
        import unittest

        raise unittest.SkipTest("later")

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "runtime_raised_skip_exception",
        """
        import pytest

        def test_fake_stack_end_to_end() -> None:
            raise pytest.skip.Exception("later")
        """,
    ),
    (
        "helper_function_skips",
        """
        import pytest

        def _skip_helper() -> None:
            pytest.skip("later")

        def test_fake_stack_end_to_end() -> None:
            _skip_helper()
            assert 1 == 1
        """,
    ),
    (
        "helper_function_importorskip",
        """
        import pytest

        def _require_stack() -> None:
            pytest.importorskip("some_missing_dependency")

        def test_fake_stack_end_to_end() -> None:
            _require_stack()
            assert 1 == 1
        """,
    ),
    (
        "conditional_runtime_skip",
        """
        import pytest

        def test_fake_stack_end_to_end() -> None:
            if True:
                pytest.skip("later")
            assert 1 == 1
        """,
    ),
    (
        "module_level_helper_skips",
        """
        import pytest

        def _require_dependency() -> None:
            pytest.importorskip("some_missing_dependency")

        _require_dependency()

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "fixture_skips_via_parameter",
        """
        import pytest

        @pytest.fixture
        def stack_ready():
            pytest.skip("later")

        def test_fake_stack_end_to_end(stack_ready) -> None:
            assert stack_ready
        """,
    ),
    (
        "fixture_skips_via_usefixtures",
        """
        import pytest

        @pytest.fixture
        def stack_ready():
            pytest.skip("later")

        @pytest.mark.usefixtures("stack_ready")
        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "module_usefixtures_skips",
        """
        import pytest

        @pytest.fixture
        def stack_ready():
            pytest.skip("later")

        pytestmark = pytest.mark.usefixtures("stack_ready")

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "autouse_fixture_skips",
        """
        import pytest

        @pytest.fixture(autouse=True)
        def stack_ready():
            pytest.skip("later")

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "fixture_dependency_chain_skips",
        """
        import pytest

        @pytest.fixture
        def dep():
            pytest.skip("later")

        @pytest.fixture
        def stack_ready(dep):
            return True

        def test_fake_stack_end_to_end(stack_ready) -> None:
            assert stack_ready
        """,
    ),
    (
        "getfixturevalue_skips",
        """
        import pytest

        @pytest.fixture
        def stack_ready():
            pytest.skip("later")

        def test_fake_stack_end_to_end(request) -> None:
            request.getfixturevalue("stack_ready")
            assert 1 == 1
        """,
    ),
    (
        "lambda_skip_in_body",
        """
        import pytest

        def test_fake_stack_end_to_end() -> None:
            _skip = lambda: pytest.skip("later")
            _skip()
            assert 1 == 1
        """,
    ),
    (
        "module_level_marker_reassignment",
        """
        import pytest

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1

        test_fake_stack_end_to_end = pytest.mark.skip(reason="later")(test_fake_stack_end_to_end)
        """,
    ),
    (
        "getattr_skip_in_body",
        """
        import pytest

        def test_fake_stack_end_to_end() -> None:
            getattr(pytest, "skip")("later")
            assert 1 == 1
        """,
    ),
    (
        "pytestmark_append_skip",
        """
        import pytest

        pytestmark = []
        pytestmark.append(pytest.mark.skip(reason="later"))

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "pytestmark_ifexp_skip",
        """
        import pytest

        pytestmark = pytest.mark.skip(reason="later") if True else []

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "conditional_marker_reassignment",
        """
        import pytest

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1

        if True:
            test_fake_stack_end_to_end = pytest.mark.skip(reason="later")(test_fake_stack_end_to_end)
        """,
    ),
    (
        "module_level_iife_lambda_skip",
        """
        import pytest

        (lambda: pytest.skip("later"))()

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "shadowed_by_skipping_definition",
        """
        import pytest

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1

        def test_fake_stack_end_to_end() -> None:
            pytest.skip("later")
        """,
    ),
    (
        "pytestmark_alias_append_skip",
        """
        import pytest

        pytestmark = []
        pm = pytestmark
        pm.append(pytest.mark.skip(reason="later"))

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "pytestmark_helper_mutation_skip",
        """
        import pytest

        pytestmark = []


        def _apply() -> None:
            pytestmark.append(pytest.mark.skip(reason="later"))


        _apply()


        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "pytestmark_subscript_assignment_skip",
        """
        import pytest

        pytestmark = [None]
        pytestmark[0] = pytest.mark.skip(reason="later")

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "pytestmark_extend_marker_variable_skip",
        """
        import pytest

        markers = [pytest.mark.skip(reason="later")]
        pytestmark = []
        pytestmark.extend(markers)

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "pytestmark_mutated_marker_variable_skip",
        """
        import pytest

        markers = []
        markers.append(pytest.mark.skip(reason="later"))
        pytestmark = []
        pytestmark.extend(markers)

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "pytestmark_subscript_marker_variable_skip",
        """
        import pytest

        markers = [pytest.mark.skip(reason="later")]
        pytestmark = []
        pytestmark.append(markers[0])

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "pytestmark_helper_local_marker_skip",
        """
        import pytest

        pytestmark = []


        def _apply() -> None:
            marker = pytest.mark.skip(reason="later")
            pytestmark.append(marker)


        _apply()


        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "pytestmark_helper_local_list_skip",
        """
        import pytest

        pytestmark = []


        def _apply() -> None:
            markers = [pytest.mark.skip(reason="later")]
            pytestmark.extend(markers)


        _apply()


        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "pytestmark_list_append_function_form",
        """
        import pytest

        pytestmark = []
        list.append(pytestmark, pytest.mark.skip(reason="later"))

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "pytestmark_bound_method_alias",
        """
        import pytest

        pytestmark = []
        _append = pytestmark.append
        _append(pytest.mark.skip(reason="later"))

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "pytestmark_tuple_alias",
        """
        import pytest

        pytestmark = []
        pm, _ = pytestmark, None
        pm.append(pytest.mark.skip(reason="later"))

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "pytestmark_class_method_mutation",
        """
        import pytest

        pytestmark = []


        class _Applier:
            @staticmethod
            def apply() -> None:
                pytestmark.append(pytest.mark.skip(reason="later"))


        _Applier.apply()


        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "pytestmark_walrus_assignment",
        """
        import pytest

        if (pytestmark := [pytest.mark.skip(reason="later")]):
            pass

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "pytestmark_list_unpacking_alias",
        """
        import pytest

        pytestmark = []
        [pm, _x] = [pytestmark, None]
        pm.append(pytest.mark.skip(reason="later"))

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "pytestmark_augassign_marker_container",
        """
        import pytest

        markers = []
        markers += [pytest.mark.skip(reason="later")]
        pytestmark = []
        pytestmark.extend(markers)

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "pytestmark_comprehension_marker_container",
        """
        import pytest

        markers = [pytest.mark.skip(reason=reason) for reason in ["later"]]
        pytestmark = []
        pytestmark.extend(markers)

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "pytestmark_list_call_marker_container",
        """
        import pytest

        markers = [pytest.mark.skip(reason="later")]
        pytestmark = list(markers)

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "pytestmark_class_attribute_marker_container",
        """
        import pytest

        pytestmark = []


        class _Applier:
            markers = []
            markers.append(pytest.mark.skip(reason="later"))


        pytestmark.extend(_Applier.markers)


        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "pytestmark_helper_local_container_alias",
        """
        import pytest

        pytestmark = []


        def _apply() -> None:
            pm = pytestmark
            pm.append(pytest.mark.skip(reason="later"))


        _apply()


        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "pytestmark_helper_bound_method_alias",
        """
        import pytest

        pytestmark = []


        def _apply() -> None:
            append = pytestmark.append
            append(pytest.mark.skip(reason="later"))


        _apply()


        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "pytestmark_comprehension_over_marker_container",
        """
        import pytest

        markers = (pytest.mark.skip(reason="later"),)
        pytestmark = [marker for marker in markers]

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "pytestmark_helper_local_unpack_alias",
        """
        import pytest

        pytestmark = []


        def _apply() -> None:
            [pm, _x] = [pytestmark, None]
            pm.append(pytest.mark.skip(reason="later"))


        _apply()


        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "pytestmark_class_attribute_augassign",
        """
        import pytest

        pytestmark = []


        class _Applier:
            markers = []


        _Applier.markers += [pytest.mark.skip(reason="later")]
        pytestmark.extend(_Applier.markers)


        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "pytestmark_class_body_subscript_assignment",
        """
        import pytest

        pytestmark = []


        class _Applier:
            markers = [None]
            markers[0] = pytest.mark.skip(reason="later")


        pytestmark.extend(_Applier.markers)


        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "pytestmark_container_subscript_assignment",
        """
        import pytest

        markers = [None]
        markers[0] = pytest.mark.skip(reason="later")
        pytestmark = markers

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "pytestmark_class_body_bound_method_alias",
        """
        import pytest

        pytestmark = []


        class _Applier:
            markers = []
            add = markers.append
            add(pytest.mark.skip(reason="later"))


        pytestmark.extend(_Applier.markers)


        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "pytestmark_transitive_helper_mutation",
        """
        import pytest

        pytestmark = []


        def _inner() -> None:
            pytestmark.append(pytest.mark.skip(reason="later"))


        def _outer() -> None:
            _inner()


        _outer()


        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "pytestmark_instance_method_mutation",
        """
        import pytest

        pytestmark = []


        class _Applier:
            def apply(self) -> None:
                pytestmark.append(pytest.mark.skip(reason="later"))


        _Applier().apply()


        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "pytestmark_helper_parameter_mutation",
        """
        import pytest

        pytestmark = []


        def _add(container) -> None:
            container.append(pytest.mark.skip(reason="later"))


        _add(pytestmark)


        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "runtime_local_skip_alias",
        """
        import pytest

        def test_fake_stack_end_to_end() -> None:
            s = pytest.skip
            s("later")
            assert 1 == 1
        """,
    ),
    (
        "class_staticmethod_helper_skip",
        """
        import pytest

        class H:
            @staticmethod
            def halt() -> None:
                pytest.skip("later")

        def test_fake_stack_end_to_end() -> None:
            H.halt()
            assert 1 == 1
        """,
    ),
    (
        "helper_alias_skip",
        """
        import pytest

        def stop() -> None:
            pytest.skip("later")

        def test_fake_stack_end_to_end() -> None:
            f = stop
            f()
            assert 1 == 1
        """,
    ),
    (
        "module_dunder_test_false",
        """
        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1

        test_fake_stack_end_to_end.__test__ = False
        """,
    ),
    (
        "module_setattr_dunder_test_false",
        """
        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1

        setattr(test_fake_stack_end_to_end, "__test__", False)
        """,
    ),
    (
        "getfixturevalue_constant_name",
        """
        import pytest

        @pytest.fixture
        def skip_fixture():
            pytest.skip("later")

        def test_fake_stack_end_to_end(request) -> None:
            name = "skip_fixture"
            request.getfixturevalue(name)
            assert 1 == 1
        """,
    ),
    (
        "getattr_decorator_skip",
        """
        import pytest

        @getattr(pytest, "mark").skip(reason="later")
        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "getattr_assigned_skip",
        """
        import pytest

        skip = getattr(pytest, "skip")

        def test_fake_stack_end_to_end() -> None:
            skip("later")
            assert 1 == 1
        """,
    ),
    (
        "conditional_local_skip_alias_override",
        """
        import pytest

        def test_fake_stack_end_to_end() -> None:
            s = pytest.skip
            if False:
                s = print
            s("later")
            assert 1 == 1
        """,
    ),
    (
        "conditional_helper_alias_override",
        """
        import pytest

        def stop() -> None:
            pytest.skip("later")

        def test_fake_stack_end_to_end() -> None:
            f = stop
            if False:
                f = len
            f()
            assert 1 == 1
        """,
    ),
    (
        "local_import_pytest_alias",
        """
        def test_fake_stack_end_to_end() -> None:
            import pytest as p

            p.skip("later")
            assert 1 == 1
        """,
    ),
    (
        "local_from_pytest_import_skip_alias",
        """
        def test_fake_stack_end_to_end() -> None:
            from pytest import skip as s

            s("later")
            assert 1 == 1
        """,
    ),
    (
        "walrus_skip_alias",
        """
        import pytest

        def test_fake_stack_end_to_end() -> None:
            (s := pytest.skip)("later")
            assert 1 == 1
        """,
    ),
    (
        "module_lambda_helper_skip",
        """
        import pytest

        stop = lambda: pytest.skip("later")

        def test_fake_stack_end_to_end() -> None:
            stop()
            assert 1 == 1
        """,
    ),
    (
        "conditional_module_alias_skip",
        """
        import pytest

        if True:
            s = pytest.skip
        else:
            s = print

        def test_fake_stack_end_to_end() -> None:
            s("later")
            assert 1 == 1
        """,
    ),
    (
        "conditional_getfixturevalue_constant",
        """
        import pytest

        @pytest.fixture
        def skip_fixture():
            pytest.skip("later")

        def test_fake_stack_end_to_end(request) -> None:
            if True:
                name = "skip_fixture"
            else:
                name = "ok"
            request.getfixturevalue(name)
            assert 1 == 1
        """,
    ),
    (
        "module_constant_getfixturevalue",
        """
        import pytest

        SKIP_FIXTURE = "skip_fixture"

        @pytest.fixture
        def skip_fixture():
            pytest.skip("later")

        def test_fake_stack_end_to_end(request) -> None:
            request.getfixturevalue(SKIP_FIXTURE)
            assert 1 == 1
        """,
    ),
    (
        "conditional_module_constant_getfixturevalue",
        """
        import pytest

        name = "skip_fixture"
        if False:
            name = "ok"

        @pytest.fixture
        def skip_fixture():
            pytest.skip("later")

        def test_fake_stack_end_to_end(request) -> None:
            request.getfixturevalue(name)
            assert 1 == 1
        """,
    ),
    (
        "module_dunder_test_empty_list",
        """
        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1

        test_fake_stack_end_to_end.__test__ = []
        """,
    ),
    (
        "module_dunder_test_empty_set_call",
        """
        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1

        test_fake_stack_end_to_end.__test__ = set()
        """,
    ),
    (
        "module_dunder_test_aliased_target",
        """
        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1

        alias = test_fake_stack_end_to_end
        alias.__test__ = False
        """,
    ),
    (
        "conditional_expression_module_skip_alias",
        """
        import pytest

        s = pytest.skip if True else print

        def test_fake_stack_end_to_end() -> None:
            s("later")
            assert 1 == 1
        """,
    ),
    (
        "conditional_expression_local_skip_alias",
        """
        import pytest

        def test_fake_stack_end_to_end() -> None:
            s = pytest.skip if True else print
            s("later")
            assert 1 == 1
        """,
    ),
    (
        "boolop_module_skip_alias",
        """
        import pytest

        s = pytest.skip or print

        def test_fake_stack_end_to_end() -> None:
            s("later")
            assert 1 == 1
        """,
    ),
    (
        "conditional_expression_getfixturevalue_constant",
        """
        import pytest

        @pytest.fixture
        def skip_fixture():
            pytest.skip("later")

        def test_fake_stack_end_to_end(request) -> None:
            name = "skip_fixture" if True else "ok"
            request.getfixturevalue(name)
            assert 1 == 1
        """,
    ),
    (
        "module_lambda_reassigned_alias_skip",
        """
        import pytest

        s = print
        s = pytest.skip
        stop = lambda: s("later")

        def test_fake_stack_end_to_end() -> None:
            stop()
            assert 1 == 1
        """,
    ),
    (
        "module_lambda_conditional_alias_skip",
        """
        import pytest

        s = print
        if True:
            s = pytest.skip
        stop = lambda: s("later")

        def test_fake_stack_end_to_end() -> None:
            stop()
            assert 1 == 1
        """,
    ),
    (
        "module_direct_lambda_call_skip",
        """
        import pytest

        s = print
        s = pytest.skip
        (lambda: s("later"))()

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "module_dunder_test_empty_frozenset",
        """
        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1

        test_fake_stack_end_to_end.__test__ = frozenset()
        """,
    ),
    (
        "module_dunder_test_empty_range",
        """
        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1

        test_fake_stack_end_to_end.__test__ = range(0)
        """,
    ),
    (
        "module_dunder_test_unpacked_alias_target",
        """
        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1

        alias, = (test_fake_stack_end_to_end,)
        alias.__test__ = False
        """,
    ),
    (
        "module_dunder_test_walrus_alias_target",
        """
        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1

        if (alias := test_fake_stack_end_to_end):
            alias.__test__ = False
        """,
    ),
    (
        "module_walrus_skip_alias",
        """
        import pytest

        x = (s := pytest.skip)

        def test_fake_stack_end_to_end() -> None:
            s("later")
            assert 1 == 1
        """,
    ),
    (
        "module_walrus_getfixturevalue_constant",
        """
        import pytest

        x = (name := "skip_fixture")

        @pytest.fixture
        def skip_fixture():
            pytest.skip("later")

        def test_fake_stack_end_to_end(request) -> None:
            request.getfixturevalue(name)
            assert 1 == 1
        """,
    ),
    (
        "decorator_tuple_unpack_alias",
        """
        import pytest

        m, _ = pytest.mark, None

        @m.skip(reason="later")
        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "decorator_walrus_alias",
        """
        import pytest

        (m := pytest.mark)

        @m.skip(reason="later")
        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "decorator_conditional_alias",
        """
        import pytest

        if True:
            m = pytest.mark
        else:
            m = None

        @m.skip(reason="later")
        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "decorator_tuple_unpack_skip_alias",
        """
        import pytest

        s, _ = pytest.mark.skip, None

        @s(reason="later")
        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "pytestmark_walrus_alias",
        """
        import pytest

        pytestmark = []
        (pm := pytestmark)
        pm.append(pytest.mark.skip(reason="later"))

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "pytestmark_walrus_alias_conditional",
        """
        import pytest

        pytestmark = []
        if True:
            (pm := pytestmark)
            pm.append(pytest.mark.skip(reason="later"))

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "tuple_unpack_skip_alias",
        """
        import pytest

        s, _ = pytest.skip, None

        def test_fake_stack_end_to_end() -> None:
            s("later")
            assert 1 == 1
        """,
    ),
    (
        "tuple_unpack_helper_alias",
        """
        import pytest

        def stop() -> None:
            pytest.skip("later")

        def test_fake_stack_end_to_end() -> None:
            f, _ = stop, None
            f()
            assert 1 == 1
        """,
    ),
    (
        "helper_returns_pytestmark_skip",
        """
        import pytest

        def marks():
            return [pytest.mark.skip(reason="later")]

        pytestmark = marks()

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "helper_returns_pytestmark_skip_extended",
        """
        import pytest

        def marks():
            return [pytest.mark.skip(reason="later")]

        markers = marks()
        pytestmark = []
        pytestmark.extend(markers)

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "decorator_helper_returns_skip",
        """
        import pytest

        def deco(f):
            return pytest.mark.skip(reason="later")(f)

        @deco
        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "helper_returns_local_skip_list",
        """
        import pytest

        def marks():
            m = [pytest.mark.skip(reason="later")]
            return m

        pytestmark = marks()

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "helper_returns_alias_skip_list",
        """
        import pytest

        def marks():
            mark = pytest.mark.skip(reason="later")
            return [mark]

        pytestmark = marks()

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "helper_returns_appended_skip_list",
        """
        import pytest

        def marks():
            m = []
            if True:
                m.append(pytest.mark.skip(reason="later"))
            return m

        pytestmark = marks()

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "helper_returns_alias_skip_decorator",
        """
        import pytest

        def deco():
            d = pytest.mark
            return d.skip(reason="later")

        @deco()
        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "lambda_helper_returns_skip_list",
        """
        import pytest

        marks = lambda: [pytest.mark.skip(reason="later")]

        pytestmark = marks()

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "lambda_helper_returns_skip_decorator",
        """
        import pytest

        deco = lambda f: pytest.mark.skip(reason="later")(f)

        @deco
        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "helper_returns_skip_callable",
        """
        import pytest

        def get_skip():
            return pytest.skip

        def test_fake_stack_end_to_end() -> None:
            get_skip()("later")
            assert 1 == 1
        """,
    ),
    (
        "nested_tuple_unpack_skip_alias",
        """
        import pytest

        (_, (s, _)) = (None, (pytest.skip, None))

        def test_fake_stack_end_to_end() -> None:
            s("later")
            assert 1 == 1
        """,
    ),
    (
        "nested_tuple_unpack_decorator_alias",
        """
        import pytest

        (_, (s, _)) = (None, (pytest.mark.skip, None))

        @s(reason="later")
        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "nested_tuple_unpack_local_skip_alias",
        """
        import pytest

        def test_fake_stack_end_to_end() -> None:
            (_, (s, _)) = (None, (pytest.skip, None))
            s("later")
            assert 1 == 1
        """,
    ),
    (
        "pytestmark_setitem_skip",
        """
        import pytest

        pytestmark = [None]
        pytestmark.__setitem__(0, pytest.mark.skip(reason="later"))

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "pytestmark_iadd_skip",
        """
        import pytest

        pytestmark = []
        pytestmark.__iadd__([pytest.mark.skip(reason="later")])

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "pytestmark_class_attribute_mutation_skip",
        """
        import pytest

        class C:
            marks = []

        C.marks.append(pytest.mark.skip(reason="later"))
        pytestmark = C.marks

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "lambda_fixture_skips_via_parameter",
        """
        import pytest

        stack_ready = pytest.fixture(lambda: pytest.skip("later"))

        def test_fake_stack_end_to_end(stack_ready) -> None:
            assert stack_ready
        """,
    ),
    (
        "lambda_fixture_skips_via_getfixturevalue",
        """
        import pytest

        stack_ready = pytest.fixture(lambda: pytest.skip("later"))

        def test_fake_stack_end_to_end(request) -> None:
            request.getfixturevalue("stack_ready")
            assert 1 == 1
        """,
    ),
    (
        "autouse_lambda_fixture_skips",
        """
        import pytest

        stack_ready = pytest.fixture(lambda: pytest.skip("later"), autouse=True)

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "autouse_lambda_fixture_chained_skips",
        """
        import pytest

        stack_ready = pytest.fixture(autouse=True)(lambda: pytest.skip("later"))

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "nested_tuple_pytestmark_container_alias",
        """
        import pytest

        pytestmark = []
        (_, (pm, _)) = (None, (pytestmark, None))
        pm.append(pytest.mark.skip(reason="later"))

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "nested_tuple_pytestmark_bound_method_alias",
        """
        import pytest

        pytestmark = []
        (_, (add, _)) = (None, (pytestmark.append, None))
        add(pytest.mark.skip(reason="later"))

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "nested_tuple_test_attribute_alias",
        """
        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1

        ((t, _), _) = ((test_fake_stack_end_to_end, None), None)
        t.__test__ = False
        """,
    ),
    (
        "transitive_helper_parameter_mutation",
        """
        import pytest

        pytestmark = []

        def _add(container):
            container.append(pytest.mark.skip(reason="later"))

        def _apply():
            _add(pytestmark)

        _apply()

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "transitive_helper_parameter_forwarding",
        """
        import pytest

        pytestmark = []

        def _add(container):
            container.append(pytest.mark.skip(reason="later"))

        def _forward(c):
            _add(c)

        def _apply():
            _forward(pytestmark)

        _apply()

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "lambda_fixture_helper_skips_autouse",
        """
        import pytest

        def _skip():
            pytest.skip("later")

        stack_ready = pytest.fixture(lambda: _skip(), autouse=True)

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "lambda_fixture_dependency_chain_skips",
        """
        import pytest

        @pytest.fixture
        def dep():
            pytest.skip("later")

        stack_ready = pytest.fixture(autouse=True)(lambda dep: dep)

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "helper_parameter_bound_method_alias_mutation",
        """
        import pytest

        pytestmark = []

        def _add(container):
            add = container.append
            add(pytest.mark.skip(reason="later"))

        def _apply():
            _add(pytestmark)

        _apply()

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "transitive_helper_container_alias_forwarding",
        """
        import pytest

        pytestmark = []

        def _add(container):
            container.append(pytest.mark.skip(reason="later"))

        def _forward(c):
            d = c
            _add(d)

        def _apply():
            _forward(pytestmark)

        _apply()

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "immediate_lambda_pytestmark_mutation",
        """
        import pytest

        pytestmark = []
        (lambda: pytestmark.append(pytest.mark.skip(reason="later")))()

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "immediate_lambda_helper_pytestmark_mutation",
        """
        import pytest

        pytestmark = []

        def _apply():
            pytestmark.append(pytest.mark.skip(reason="later"))

        (lambda: _apply())()

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "module_pytestmark_tuple_unpack_skip",
        """
        import pytest

        _, pytestmark = None, [pytest.mark.skip(reason="later")]

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "module_pytestmark_single_unpack_skip",
        """
        import pytest

        pytestmark, = ([pytest.mark.skip(reason="later")],)

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "module_pytestmark_list_unpack_skip",
        """
        import pytest

        [_, pytestmark] = [None, [pytest.mark.xfail(reason="later")]]

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "module_pytestmark_nested_unpack_skip",
        """
        import pytest

        (_, (pytestmark, _)) = (None, ([pytest.mark.skip(reason="later")], None))

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "module_pytestmark_unpack_alias_value_skip",
        """
        import pytest

        markers = [pytest.mark.skip(reason="later")]
        _, pytestmark = None, markers

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "module_pytestmark_unpack_nonliteral_skip",
        """
        import pytest

        pair = (None, [pytest.mark.skip(reason="later")])
        _, pytestmark = pair

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "module_pytestmark_starred_unpack_skip",
        """
        import pytest

        *_, pytestmark = None, None, [pytest.mark.skip(reason="later")]

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "module_pytestmark_starred_target_skip",
        """
        import pytest

        *pytestmark, = [pytest.mark.skip(reason="later")]

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "module_pytestmark_lambda_return_skip",
        """
        import pytest

        pytestmark = (lambda: [pytest.mark.skip(reason="later")])()

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "module_pytestmark_lambda_return_xfail",
        """
        import pytest

        pytestmark = (lambda: [pytest.mark.xfail(reason="later")])()

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "module_pytestmark_lambda_return_bare_marker",
        """
        import pytest

        pytestmark = (lambda: pytest.mark.skipif(True, reason="later"))()

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "module_pytestmark_lambda_args_skip",
        """
        import pytest

        pytestmark = (lambda reason: [pytest.mark.skip(reason=reason)])("later")

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "module_pytestmark_lambda_named_container_skip",
        """
        import pytest

        markers = [pytest.mark.skip(reason="later")]
        pytestmark = (lambda: [marker for marker in markers])()

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "module_pytestmark_lambda_usefixtures_skip",
        """
        import pytest

        @pytest.fixture
        def skip_fixture():
            pytest.skip("later")

        pytestmark = (lambda: [pytest.mark.usefixtures("skip_fixture")])()

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "module_pytestmark_lambda_argument_skip",
        """
        import pytest

        pytestmark = (lambda marks: marks)([pytest.mark.skip(reason="later")])

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "module_pytestmark_lambda_keyword_skip",
        """
        import pytest

        pytestmark = (lambda marks=None: marks)(marks=[pytest.mark.skip(reason="later")])

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "module_pytestmark_lambda_default_skip",
        """
        import pytest

        pytestmark = (lambda marks=[pytest.mark.skip(reason="later")]: marks)()

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "module_pytestmark_lambda_closure_skip",
        """
        import pytest

        pytestmark = (lambda marks: lambda: marks)([pytest.mark.skip(reason="later")])()

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "decorator_immediate_lambda_skip",
        """
        import pytest

        @(lambda: pytest.mark.skip(reason="later"))()
        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "pytestmark_helper_unpack_global_skip",
        """
        import pytest

        def _apply():
            global pytestmark
            _, pytestmark = None, [pytest.mark.skip(reason="later")]

        _apply()

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "module_pytestmark_lambda_skip_factory_arg",
        """
        import pytest

        pytestmark = (lambda f: f(reason="later"))(pytest.mark.skip)

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "module_pytestmark_lambda_dict_unpack_kwargs",
        """
        import pytest

        pytestmark = (lambda marks: marks)(**{"marks": [pytest.mark.skip(reason="later")]})

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "module_pytestmark_lambda_starred_args",
        """
        import pytest

        pytestmark = (lambda a, b: b)(*[None, [pytest.mark.skip(reason="later")]])

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "module_pytestmark_lambda_unresolved_starred",
        """
        import pytest

        pair = [None, [pytest.mark.skip(reason="later")]]
        pytestmark = (lambda a, b: b)(*pair)

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "module_pytestmark_lambda_mapping_kwargs",
        """
        import pytest

        mapping = {"marks": [pytest.mark.skip(reason="later")]}
        pytestmark = (lambda **marks: marks)(**mapping)

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "module_pytestmark_lambda_boolop",
        """
        import pytest

        pytestmark = (lambda: [] or [pytest.mark.skip(reason="later")])()

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "module_pytestmark_lambda_vararg_skip",
        """
        import pytest

        pytestmark = (lambda *marks: marks)([pytest.mark.skip(reason="later")])

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "module_pytestmark_lambda_vararg_unresolved_starred",
        """
        import pytest

        pair = ([pytest.mark.skip(reason="later")],)
        pytestmark = (lambda *marks: marks[0])(*pair)

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "module_pytestmark_lambda_kwonly_skip",
        """
        import pytest

        pytestmark = (lambda *, marks=None: marks)(marks=[pytest.mark.skip(reason="later")])

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "module_pytestmark_lambda_kwonly_default_skip",
        """
        import pytest

        pytestmark = (lambda *, marks=[pytest.mark.skip(reason="later")]: marks)()

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "module_pytestmark_lambda_kwargs_skip",
        """
        import pytest

        pytestmark = (lambda **marks: marks["marks"])(**{"marks": [pytest.mark.skip(reason="later")]})

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "pytestmark_helper_parameter_unpack_skip",
        """
        import pytest

        def _apply(pair):
            global pytestmark
            _, pytestmark = pair

        _apply((None, [pytest.mark.skip(reason="later")]))

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "pytestmark_helper_parameter_unpack_forwarded",
        """
        import pytest

        def _apply(pair):
            global pytestmark
            _, pytestmark = pair

        def _outer(value):
            _apply(value)

        _outer((None, [pytest.mark.skip(reason="later")]))

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "pytestmark_helper_global_unpack_starred_skip",
        """
        import pytest

        def _apply():
            global pytestmark
            *_, pytestmark = None, None, [pytest.mark.skip(reason="later")]

        _apply()

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "pytestmark_starred_alias_skip",
        """
        import pytest

        pytestmark = []
        *_, pm = None, None, pytestmark
        pm.append(pytest.mark.skip(reason="later"))

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "module_pytestmark_nonliteral_starred_target_skip",
        """
        import pytest

        pair = [pytest.mark.skip(reason="later")]
        *pytestmark, = pair

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "module_pytestmark_returned_lambda_skip",
        """
        import pytest

        pytestmark = ((lambda f: f)(lambda: [pytest.mark.skip(reason="later")]))()

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "module_pytestmark_lambda_invokes_lambda_skip",
        """
        import pytest

        pytestmark = (lambda f: f())(lambda: [pytest.mark.skip(reason="later")])

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "module_pytestmark_lambda_returns_identity_lambda_skip",
        """
        import pytest

        pytestmark = ((lambda f: f)(lambda g: g))([pytest.mark.skip(reason="later")])

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "module_pytestmark_returned_lambda_default_skip",
        """
        import pytest

        pytestmark = (lambda: lambda marks=(pytest.mark.skip(reason="later"),): marks)()()

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "module_pytestmark_nested_lambda_default_from_argument_skip",
        """
        import pytest

        pytestmark = ((lambda marks: lambda value=marks: value)([pytest.mark.skip(reason="later")]))()

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "decorator_returned_lambda_skip",
        """
        import pytest

        @((lambda f: f)(lambda: pytest.mark.skip))()
        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "module_pytestmark_lambda_named_mapping_kwargs_skip",
        """
        import pytest

        mapping = {"marks": [pytest.mark.skip(reason="later")]}
        pytestmark = (lambda marks: marks)(**mapping)

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "pytestmark_helper_parameter_local_alias_skip",
        """
        import pytest

        def _apply(pair):
            global pytestmark
            pm = pair
            pytestmark = pm

        _apply([pytest.mark.skip(reason="later")])

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "pytestmark_helper_parameter_local_alias_append_skip",
        """
        import pytest

        pytestmark = []

        def _apply(mark):
            add = pytestmark.append
            add(mark)

        _apply(pytest.mark.skip(reason="later"))

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "pytestmark_helper_parameter_default_skip",
        """
        import pytest

        def _apply(pair=(None, [pytest.mark.skip(reason="later")])):
            global pytestmark
            _, pytestmark = pair

        _apply()

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "pytestmark_helper_parameter_append_skip",
        """
        import pytest

        pytestmark = []

        def _apply(mark):
            pytestmark.append(mark)

        _apply(pytest.mark.skip(reason="later"))

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "pytestmark_helper_parameter_extend_skip",
        """
        import pytest

        pytestmark = []

        def _apply(marks):
            pytestmark.extend(marks)

        _apply([pytest.mark.skip(reason="later")])

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "pytestmark_helper_parameter_local_alias_forwarded",
        """
        import pytest

        def _apply(pair):
            global pytestmark
            _, pytestmark = pair

        def _outer(value):
            alias = value
            _apply(alias)

        _outer((None, [pytest.mark.skip(reason="later")]))

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "pytestmark_helper_parameter_zero_parameter_wrapper",
        """
        import pytest

        def _apply(pair):
            global pytestmark
            _, pytestmark = pair

        def _outer():
            _apply((None, [pytest.mark.skip(reason="later")]))

        _outer()

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "pytestmark_helper_parameter_starred_call",
        """
        import pytest

        def _apply(pair):
            global pytestmark
            _, pytestmark = pair

        _apply(*[(None, [pytest.mark.skip(reason="later")])])

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "pytestmark_helper_parameter_dict_keyword_call",
        """
        import pytest

        def _apply(pair):
            global pytestmark
            _, pytestmark = pair

        _apply(**{"pair": (None, [pytest.mark.skip(reason="later")])})

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "pytestmark_helper_augassign_parameter_skip",
        """
        import pytest

        pytestmark = []

        def _apply(pair):
            global pytestmark
            pytestmark += pair

        _apply([pytest.mark.skip(reason="later")])

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "module_pytestmark_walrus_value_skip",
        """
        import pytest

        pytestmark = (m := [pytest.mark.skip(reason="later")])

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "module_pytestmark_lambda_walrus_value_skip",
        """
        import pytest

        pytestmark = (lambda: (m := [pytest.mark.skip(reason="later")]))()

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "pytestmark_helper_container_parameter_append_skip",
        """
        import pytest

        pytestmark = []

        def _apply(container, mark):
            container.append(mark)

        _apply(pytestmark, pytest.mark.skip(reason="later"))

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "pytestmark_helper_container_parameter_extend_skip",
        """
        import pytest

        pytestmark = []

        def _apply(container, marks):
            container.extend(marks)

        _apply(pytestmark, [pytest.mark.skip(reason="later")])

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "pytestmark_helper_local_container_append_skip",
        """
        import pytest

        pytestmark = []

        def _apply(mark):
            tmp = []
            tmp.append(mark)
            pytestmark.extend(tmp)

        _apply(pytest.mark.skip(reason="later"))

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "pytestmark_helper_identity_return_skip",
        """
        import pytest

        def _id(value):
            return value

        pytestmark = _id([pytest.mark.skip(reason="later")])

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "pytestmark_helper_local_alias_forward_skip",
        """
        import pytest

        def _apply(pair):
            global pytestmark
            _, pytestmark = pair

        def _outer(value):
            f = _apply
            f(value)

        _outer((None, [pytest.mark.skip(reason="later")]))

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "module_lambda_setter_pytestmark_mutation_skip",
        """
        import pytest

        pytestmark = []
        setter = lambda mark: pytestmark.append(mark)
        setter(pytest.mark.skip(reason="later"))

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "module_lambda_static_pytestmark_mutation_skip",
        """
        import pytest

        pytestmark = []
        setter = lambda: pytestmark.append(pytest.mark.skip(reason="later"))
        setter()

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "module_pytestmark_lambda_calls_returning_helper_skip",
        """
        import pytest

        _mk = lambda: [pytest.mark.skip(reason="later")]
        pytestmark = (lambda f: f())(_mk)

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "pytestmark_helper_kwargs_parameter_skip",
        """
        import pytest

        def _apply(**kw):
            global pytestmark
            pytestmark = list(kw.values())

        _apply(skip=pytest.mark.skip(reason="later"))

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "module_comprehension_target_keeps_pytestmark_skip",
        """
        import pytest

        pytestmark = []

        def _h():
            [pytestmark for pytestmark in [0]]
            pytestmark.append(pytest.mark.skip(reason="later"))

        _h()

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "module_lambda_identity_return_skip",
        """
        import pytest

        _id = lambda x: x
        pytestmark = _id([pytest.mark.skip(reason="later")])

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "module_lambda_wrap_return_skip",
        """
        import pytest

        _wrap = lambda x: [x]
        pytestmark = _wrap(pytest.mark.skip(reason="later"))

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "module_immediate_lambda_pytestmark_mutation_skip",
        """
        import pytest

        pytestmark = []
        (lambda mark: pytestmark.append(mark))(pytest.mark.skip(reason="later"))

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "pytestmark_helper_local_lambda_setter_skip",
        """
        import pytest

        pytestmark = []

        def _outer(mark):
            setter = lambda m: pytestmark.append(m)
            setter(mark)

        _outer(pytest.mark.skip(reason="later"))

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "pytestmark_helper_module_lambda_forward_skip",
        """
        import pytest

        def _apply(pair):
            global pytestmark
            _, pytestmark = pair

        _outer = lambda v: _apply(v)
        _outer((None, [pytest.mark.skip(reason="later")]))

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "pytestmark_helper_global_walrus_skip",
        """
        import pytest

        pytestmark = []

        def _h():
            global pytestmark
            (pytestmark := [pytest.mark.skip(reason="later")])

        _h()

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "pytestmark_helper_container_via_immediate_lambda_skip",
        """
        import pytest

        pytestmark = []

        def _apply(container, mark):
            (lambda c, m: c.append(m))(container, mark)

        _apply(pytestmark, pytest.mark.skip(reason="later"))

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "pytestmark_helper_dict_call_kwargs_skip",
        """
        import pytest

        def _apply(**kw):
            global pytestmark
            pytestmark = list(kw.values())

        _apply(**dict(x=pytest.mark.skip(reason="later")))

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "module_returned_helper_lambda_invoked_skip",
        """
        import pytest

        _mk = lambda: [pytest.mark.skip(reason="later")]
        pytestmark = ((lambda f: f)(_mk))()

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "pytestmark_helper_conditional_container_rebind_skip",
        """
        import pytest

        pytestmark = []

        def _helper(container, mark, flag):
            if flag:
                container = []
            else:
                container.append(mark)

        _helper(pytestmark, pytest.mark.skip(reason="later"), False)

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "pytestmark_helper_self_referential_container_rebind_skip",
        """
        import pytest

        pytestmark = []

        def _helper(container, mark):
            container = container or []
            container.append(mark)

        _helper(pytestmark, pytest.mark.skip(reason="later"))

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "pytestmark_walrus_receiver_skip",
        """
        import pytest

        pytestmark = []
        (pm := pytestmark).append(pytest.mark.skip(reason="later"))

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "pytestmark_walrus_container_alias_skip",
        """
        import pytest

        marks = []
        (alias := marks).append(pytest.mark.skip(reason="later"))
        pytestmark = marks

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "pytestmark_loop_assigned_skip_marker",
        """
        import pytest

        pytestmark = []
        for mark in [pytest.mark.skip(reason="later")]:
            pytestmark.append(mark)

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "usefixtures_constant_fixture_name",
        """
        import pytest

        SKIP_FIXTURE = "skip_fixture"

        @pytest.fixture
        def skip_fixture():
            pytest.skip("later")

        @pytest.mark.usefixtures(SKIP_FIXTURE)
        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "pytestmark_usefixtures_constant_fixture_name",
        """
        import pytest

        SKIP_FIXTURE = "skip_fixture"

        @pytest.fixture
        def skip_fixture():
            pytest.skip("later")

        pytestmark = pytest.mark.usefixtures(SKIP_FIXTURE)

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "usefixtures_concatenated_fixture_name",
        """
        import pytest

        @pytest.fixture
        def skip_fixture():
            pytest.skip("later")

        @pytest.mark.usefixtures("skip_" + "fixture")
        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "helper_invokes_skip_lambda_argument",
        """
        import pytest

        def apply(fn):
            return fn()

        pytestmark = apply(lambda: [pytest.mark.skip(reason="later")])

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "pytestmark_walrus_alias_mutated_on_following_line",
        """
        import pytest

        marks = []
        (alias := marks)
        alias.append(pytest.mark.skip(reason="later"))
        pytestmark = marks

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "pytestmark_named_expr_subscript_assignment",
        """
        import pytest

        pytestmark = []
        (pm := pytestmark)[0:0] = [pytest.mark.skip(reason="later")]

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "helper_mutates_pytestmark_with_skip_lambda_argument",
        """
        import pytest

        def apply(fn):
            pytestmark.append(fn())

        pytestmark = []
        apply(lambda: pytest.mark.skip(reason="later"))

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "helper_extends_pytestmark_with_skip_lambda_argument",
        """
        import pytest

        def apply(fn):
            pytestmark.extend(fn())

        pytestmark = []
        apply(lambda: [pytest.mark.skip(reason="later")])

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "usefixtures_marker_alias_constant",
        """
        import pytest

        SKIP_FIXTURE = "skip_fixture"

        @pytest.fixture
        def skip_fixture():
            pytest.skip("later")

        marker = pytest.mark.usefixtures(SKIP_FIXTURE)
        pytestmark = [marker]

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "usefixtures_marker_alias_concatenated",
        """
        import pytest

        @pytest.fixture
        def skip_fixture():
            pytest.skip("later")

        marker = pytest.mark.usefixtures("skip_" + "fixture")
        pytestmark = [marker]

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "module_loop_skip_alias",
        """
        import pytest

        for s in [pytest.skip]:
            s("later", allow_module_level=True)

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "body_loop_skip_alias",
        """
        import pytest

        def test_fake_stack_end_to_end() -> None:
            for s in [pytest.skip]:
                s("later")
            assert 1 == 1
        """,
    ),
    (
        "body_loop_xfail_alias",
        """
        import pytest

        def test_fake_stack_end_to_end() -> None:
            for s in [pytest.xfail]:
                s("later")
            assert 1 == 1
        """,
    ),
    (
        "body_loop_helper_alias",
        """
        import pytest

        def helper() -> None:
            pytest.skip("later")

        def test_fake_stack_end_to_end() -> None:
            for f in [helper]:
                f()
            assert 1 == 1
        """,
    ),
    (
        "module_loop_helper_alias",
        """
        import pytest

        def helper() -> None:
            pytest.skip("later")

        for f in [helper]:
            f()

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "body_loop_skip_exception_alias",
        """
        import pytest

        def test_fake_stack_end_to_end() -> None:
            for exc in [pytest.skip.Exception]:
                exc("later")
            assert 1 == 1
        """,
    ),
    (
        "runtime_pytest_skip_exception_constructor",
        """
        import pytest

        def test_fake_stack_end_to_end() -> None:
            exc = pytest.skip.Exception("later")
            assert exc is not None
        """,
    ),
    (
        "runtime_unittest_skiptest_constructor",
        """
        import unittest

        def test_fake_stack_end_to_end() -> None:
            exc = unittest.SkipTest("later")
            assert exc is not None
        """,
    ),
    (
        "usefixtures_starred_literal_fixture_name",
        """
        import pytest

        @pytest.fixture
        def skip_fixture():
            pytest.skip("later")

        @pytest.mark.usefixtures(*["skip_fixture"])
        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "usefixtures_starred_concatenated_constant_fixture_name",
        """
        import pytest

        BASE = "skip"

        @pytest.fixture
        def skip_fixture():
            pytest.skip("later")

        @pytest.mark.usefixtures(*[BASE + "_fixture"])
        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "usefixtures_starred_constant_list_fixture_name",
        """
        import pytest

        SKIP_FIXTURES = ["skip_fixture"]

        @pytest.fixture
        def skip_fixture():
            pytest.skip("later")

        pytestmark = pytest.mark.usefixtures(*SKIP_FIXTURES)

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
)


@pytest.mark.parametrize(("label", "source"), _SKIPPED_E2E_SOURCES, ids=[label for label, _ in _SKIPPED_E2E_SOURCES])
def test_supported_stack_e2e_gate_rejects_every_skip_and_xfail_form(tmp_path: Path, label: str, source: str) -> None:
    manifest = _e2e_manifest()
    _write_test_module(tmp_path, source)

    problems = GENERATOR.supported_stack_e2e_test_problems(manifest, tests_root=tmp_path)

    assert problems, f"skip form {label!r} must be rejected"


@pytest.mark.parametrize(
    "source",
    [
        """
        import pytest

        pytestmark = [pytest.mark.slow]

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
        """
        import pytest

        _, pytestmark = None, [pytest.mark.slow]

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
        """
        import pytest

        pytestmark, = ([pytest.mark.slow],)

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
        """
        import pytest

        *pytestmark, = [pytest.mark.slow]

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
        """
        import pytest

        _, other = None, [pytest.mark.skip(reason="later")]

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
        """
        import pytest

        other = [pytest.mark.skip(reason="later")]
        pytestmark = [pytest.mark.slow]

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
        """
        import pytest

        pytestmark, other = [pytest.mark.slow], [pytest.mark.skip(reason="later")]

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
        """
        import pytest

        other, pytestmark = [pytest.mark.skip(reason="later")], [pytest.mark.slow]

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
        """
        import pytest

        pytestmark = (lambda: [])()

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
        """
        import pytest

        pytestmark = (lambda: [pytest.mark.slow])()

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
        """
        import pytest

        pytestmark = (lambda marks: [pytest.mark.slow])([pytest.mark.skip(reason="later")])

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
        """
        import pytest

        pytestmark = (lambda marks=[pytest.mark.skip(reason="later")]: [])()

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
        """
        import pytest

        pytestmark = (lambda marks: marks)([pytest.mark.slow])

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
        """
        import pytest

        pytestmark = (lambda: lambda: [pytest.mark.skip(reason="later")])()

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
        """
        import pytest

        marks = [pytest.mark.skip(reason="later")]
        pytestmark = (lambda marks: marks)([pytest.mark.slow])

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
        """
        import pytest

        pytestmark, *_ = [pytest.mark.slow], [pytest.mark.skip(reason="later")]

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
        """
        import pytest

        pytestmark = [pytest.mark.slow]


        def _local():
            _, pytestmark = None, [pytest.mark.skip(reason="later")]


        _local()

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
        """
        import pytest

        pytestmark = (lambda **marks: [pytest.mark.slow])(**{"marks": [pytest.mark.skip(reason="later")]})

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
        """
        import pytest

        marks = [pytest.mark.skip(reason="later")]
        mapping = {"marks": [pytest.mark.slow]}
        pytestmark = (lambda marks: marks)(**mapping)

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
        """
        import pytest

        pytestmark = [pytest.mark.slow]


        def _h(pytestmark):
            pytestmark.append(pytest.mark.skip(reason="later"))


        _h([])

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
        """
        import pytest

        pytestmark = [pytest.mark.slow]


        def _h():
            pytestmark = []
            pytestmark.append(pytest.mark.skip(reason="later"))


        _h()

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
        """
        import pytest


        def _h(pytestmark, pair):
            pytestmark[0] = pair


        _h([], pytest.mark.skip(reason="later"))

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
        """
        import pytest

        pytestmark = []


        def _apply(container, mark):
            container.append(mark)


        _apply(pytestmark, pytest.mark.slow)

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
        """
        import pytest


        def _id(value):
            return value


        pytestmark = _id([pytest.mark.slow])

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
        """
        import pytest


        def _apply(pair):
            global pytestmark
            pair = [pytest.mark.slow]
            pytestmark = pair


        _apply([pytest.mark.skip(reason="later")])

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
        """
        import pytest


        def _apply(pair):
            global pytestmark
            pytestmark = (lambda pair: pair)([pytest.mark.slow])


        _apply([pytest.mark.skip(reason="later")])

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
        """
        import pytest

        _id = lambda x: x
        pytestmark = _id([pytest.mark.slow])

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
        """
        import pytest

        pytestmark = []


        def _apply(container, mark):
            (lambda c, m: c.append(m))(container, mark)


        _apply(pytestmark, pytest.mark.slow)

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
        """
        import pytest

        pytestmark = [pytest.mark.slow]


        def _helper(container, mark):
            container = []
            container.append(mark)


        _helper(pytestmark, pytest.mark.skip(reason="later"))

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ],
    ids=[
        "normal_marker_list",
        "tuple_unpack_non_skip",
        "single_unpack_non_skip",
        "starred_target_non_skip",
        "unrelated_unpacked_skip_name",
        "unrelated_skip_container",
        "tuple_unpack_skip_in_other_target",
        "tuple_unpack_skip_in_leading_target",
        "immediate_lambda_empty",
        "immediate_lambda_non_skip_marker",
        "immediate_lambda_ignores_unused_skip_argument",
        "immediate_lambda_ignores_unused_skip_default",
        "immediate_lambda_returns_non_skip_argument",
        "immediate_lambda_returning_deferred_lambda",
        "immediate_lambda_parameter_shadows_skip_name",
        "starred_target_ignores_skip_in_rest",
        "local_helper_unpack_ignores_module_pytestmark",
        "immediate_lambda_ignores_unused_skip_kwargs",
        "immediate_lambda_mapping_shadows_skip_name",
        "helper_parameter_shadows_module_pytestmark",
        "helper_local_rebind_shadows_module_pytestmark",
        "helper_parameter_subscript_shadows_module_pytestmark",
        "helper_container_parameter_non_skip",
        "helper_identity_return_non_skip",
        "helper_parameter_overwritten_non_skip",
        "helper_lambda_shadow_parameter_non_skip",
        "module_lambda_identity_return_non_skip",
        "helper_container_via_immediate_lambda_non_skip",
        "helper_container_rebound_non_skip",
    ],
)
def test_supported_stack_e2e_gate_accepts_non_skipping_unpack_and_lambda_forms(tmp_path: Path, source: str) -> None:
    manifest = _e2e_manifest()
    _write_test_module(tmp_path, source)

    assert not GENERATOR.supported_stack_e2e_test_problems(manifest, tests_root=tmp_path)


def test_supported_stack_e2e_gate_accepts_module_level_non_alias_calls(tmp_path: Path) -> None:
    manifest = _e2e_manifest()
    _write_test_module(
        tmp_path,
        """
        LABEL = "abc".strip()
        PARTS = "a,b".split(",")
        X = (lambda: 1)()

        def test_fake_stack_end_to_end() -> None:
            assert LABEL == "abc"
        """,
    )

    assert not GENERATOR.supported_stack_e2e_test_problems(manifest, tests_root=tmp_path)


@pytest.mark.parametrize(
    "source",
    [
        """
        import pytest

        fs = [pytest.skip]

        def test_fake_stack_end_to_end() -> None:
            fs[0]("later")
            assert 1 == 1
        """,
        """
        import pytest

        d = {"s": pytest.skip}

        def test_fake_stack_end_to_end() -> None:
            d["s"]("later")
            assert 1 == 1
        """,
    ],
    ids=["list_element", "dict_element"],
)
def test_supported_stack_e2e_gate_accepts_documented_boundary_container_skip_callable(tmp_path: Path, source: str) -> None:
    manifest = _e2e_manifest()
    _write_test_module(tmp_path, source)

    assert not GENERATOR.supported_stack_e2e_test_problems(manifest, tests_root=tmp_path)


def test_supported_stack_e2e_gate_accepts_non_skipped_dedicated_test(tmp_path: Path) -> None:
    manifest = _e2e_manifest()
    _write_test_module(
        tmp_path,
        """
        def test_fake_stack_end_to_end() -> None:
            stack = "fake-stack"
            assert stack == "fake-stack"
        """,
    )

    assert not GENERATOR.supported_stack_e2e_test_problems(manifest, tests_root=tmp_path)


def test_supported_stack_e2e_gate_accepts_repeated_underscore_token_boundary(tmp_path: Path) -> None:
    manifest = _e2e_manifest(evidence="verified by test_fake__stack__end_to_end")
    _write_test_module(
        tmp_path,
        """
        def test_fake__stack__end_to_end() -> None:
            stack = "fake-stack"
            assert stack == "fake-stack"
        """,
    )

    assert not GENERATOR.supported_stack_e2e_test_problems(manifest, tests_root=tmp_path)


def test_supported_stack_e2e_gate_accepts_call_only_proof_body(tmp_path: Path) -> None:
    manifest = _e2e_manifest()
    _write_test_module(
        tmp_path,
        """
        def test_fake_stack_end_to_end() -> None:
            run_stack_proof("fake-stack")
        """,
    )

    assert not GENERATOR.supported_stack_e2e_test_problems(manifest, tests_root=tmp_path)


def test_supported_stack_e2e_gate_ignores_skipped_siblings_and_skipped_class(tmp_path: Path) -> None:
    manifest = _e2e_manifest()
    _write_test_module(
        tmp_path,
        """
        import pytest

        @pytest.mark.skip(reason="not relevant")
        def test_other_sibling() -> None:
            assert 1 == 1


        class TestSkipped:
            pytestmark = pytest.mark.skip(reason="legacy")

            def test_something(self) -> None:
                assert 1 == 1


        def test_fake_stack_end_to_end() -> None:
            stack = "fake-stack"
            assert stack == "fake-stack"
        """,
    )

    assert not GENERATOR.supported_stack_e2e_test_problems(manifest, tests_root=tmp_path)


def test_supported_stack_e2e_gate_accepts_object_method_named_skip(tmp_path: Path) -> None:
    manifest = _e2e_manifest()
    _write_test_module(
        tmp_path,
        """
        class Helper:
            def skip(self) -> bool:
                return True


        def test_fake_stack_end_to_end() -> None:
            helper = Helper()
            helper.skip()
            assert 1 == 1
        """,
    )

    assert not GENERATOR.supported_stack_e2e_test_problems(manifest, tests_root=tmp_path)


def test_supported_stack_e2e_gate_accepts_deferred_lambda_skip(tmp_path: Path) -> None:
    manifest = _e2e_manifest()
    _write_test_module(
        tmp_path,
        """
        import pytest

        DEFERRED = lambda: pytest.skip("later")


        def test_fake_stack_end_to_end() -> None:
            stack = "fake-stack"
            assert stack == "fake-stack"
        """,
    )

    assert not GENERATOR.supported_stack_e2e_test_problems(manifest, tests_root=tmp_path)


def test_supported_stack_e2e_gate_accepts_non_skipping_conftest_fixture(tmp_path: Path) -> None:
    manifest = _e2e_manifest()
    (tmp_path / "conftest.py").write_text(
        textwrap.dedent(
            """
            import pytest


            @pytest.fixture
            def stack_ready() -> bool:
                return True
            """
        ).lstrip("\n"),
        encoding="utf-8",
    )
    _write_test_module(
        tmp_path,
        """
        def test_fake_stack_end_to_end(stack_ready) -> None:
            assert stack_ready
        """,
    )

    assert not GENERATOR.supported_stack_e2e_test_problems(manifest, tests_root=tmp_path)


@pytest.mark.parametrize(
    "conftest_source",
    [
        'collect_ignore = ["test_fake_stack.py"]\n',
        'collect_ignore_glob = ["test_fake*.py"]\n',
        'collect_ignore = []\ncollect_ignore.append("test_fake_stack.py")\n',
        'collect_ignore = []\ncollect_ignore.extend(["test_fake_stack.py"])\n',
        'collect_ignore = []\ncollect_ignore.insert(0, "test_fake_stack.py")\n',
        'collect_ignore = ["other.py"] + ["test_fake_stack.py"]\n',
        'collect_ignore = []\ncollect_ignore += ["test_fake_stack.py"]\n',
        'from pathlib import Path\ncollect_ignore = [Path("test_fake_stack.py")]\n',
        'collect_ignore = ["other.py"]\ncollect_ignore[0] = "test_fake_stack.py"\n',
    ],
    ids=[
        "collect_ignore",
        "collect_ignore_glob",
        "append",
        "extend",
        "insert",
        "list_concat",
        "augassign",
        "path_object",
        "subscript_assignment",
    ],
)
def test_supported_stack_e2e_gate_rejects_conftest_collect_ignore(tmp_path: Path, conftest_source: str) -> None:
    manifest = _e2e_manifest()
    (tmp_path / "conftest.py").write_text(conftest_source, encoding="utf-8")
    _write_test_module(
        tmp_path,
        """
        def test_fake_stack_end_to_end() -> None:
            stack = "fake-stack"
            assert stack == "fake-stack"
        """,
    )

    problems = GENERATOR.supported_stack_e2e_test_problems(manifest, tests_root=tmp_path)

    assert problems, "a conftest collect_ignore entry hiding the e2e test must reject the stack"


def test_supported_stack_e2e_gate_accepts_conftest_collect_ignore_for_another_module(tmp_path: Path) -> None:
    manifest = _e2e_manifest()
    (tmp_path / "conftest.py").write_text('collect_ignore = ["test_other.py"]\n', encoding="utf-8")
    _write_test_module(
        tmp_path,
        """
        def test_fake_stack_end_to_end() -> None:
            stack = "fake-stack"
            assert stack == "fake-stack"
        """,
    )

    assert not GENERATOR.supported_stack_e2e_test_problems(manifest, tests_root=tmp_path)


@pytest.mark.parametrize(
    "conftest_source",
    [
        'collect_ignore = ["e2e"]\n',
        'collect_ignore_glob = ["e2e"]\n',
        'collect_ignore_glob = ["e2e/*.py"]\n',
    ],
    ids=["directory_literal", "directory_glob", "nested_file_glob"],
)
def test_supported_stack_e2e_gate_rejects_conftest_ignored_directory(tmp_path: Path, conftest_source: str) -> None:
    manifest = _e2e_manifest()
    (tmp_path / "conftest.py").write_text(conftest_source, encoding="utf-8")
    subdir = tmp_path / "e2e"
    subdir.mkdir()
    _write_test_module(
        subdir,
        """
        def test_fake_stack_end_to_end() -> None:
            stack = "fake-stack"
            assert stack == "fake-stack"
        """,
    )

    problems = GENERATOR.supported_stack_e2e_test_problems(manifest, tests_root=tmp_path)

    assert problems, "a conftest ignore covering the module's directory must reject the stack"


def test_supported_stack_e2e_gate_accepts_root_glob_that_does_not_match_nested_module(tmp_path: Path) -> None:
    manifest = _e2e_manifest()
    (tmp_path / "conftest.py").write_text('collect_ignore_glob = ["test_fake*.py"]\n', encoding="utf-8")
    subdir = tmp_path / "e2e"
    subdir.mkdir()
    _write_test_module(
        subdir,
        """
        def test_fake_stack_end_to_end() -> None:
            stack = "fake-stack"
            assert stack == "fake-stack"
        """,
    )

    assert not GENERATOR.supported_stack_e2e_test_problems(manifest, tests_root=tmp_path)


def test_supported_stack_e2e_gate_rejects_conftest_autouse_lambda_fixture_skip(tmp_path: Path) -> None:
    manifest = _e2e_manifest()
    (tmp_path / "conftest.py").write_text(
        textwrap.dedent(
            """
            import pytest

            stack_ready = pytest.fixture(lambda: pytest.skip("later"), autouse=True)
            """
        ).lstrip("\n"),
        encoding="utf-8",
    )
    _write_test_module(
        tmp_path,
        """
        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    )

    problems = GENERATOR.supported_stack_e2e_test_problems(manifest, tests_root=tmp_path)

    assert problems, "an autouse lambda conftest fixture that skips must reject the module's tests"


def test_supported_stack_e2e_gate_rejects_conftest_lambda_fixture_helper_chain(tmp_path: Path) -> None:
    manifest = _e2e_manifest()
    (tmp_path / "conftest.py").write_text(
        textwrap.dedent(
            """
            import pytest


            def _skip():
                pytest.skip("later")


            stack_ready = pytest.fixture(lambda: _skip(), autouse=True)
            """
        ).lstrip("\n"),
        encoding="utf-8",
    )
    _write_test_module(
        tmp_path,
        """
        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    )

    problems = GENERATOR.supported_stack_e2e_test_problems(manifest, tests_root=tmp_path)

    assert problems, "an autouse lambda conftest fixture calling a skipping helper must reject the module's tests"


def test_supported_stack_e2e_gate_rejects_conftest_fixture_skip(tmp_path: Path) -> None:
    manifest = _e2e_manifest()
    (tmp_path / "conftest.py").write_text(
        textwrap.dedent(
            """
            import pytest


            @pytest.fixture
            def stack_ready() -> None:
                pytest.skip("later")
            """
        ).lstrip("\n"),
        encoding="utf-8",
    )
    _write_test_module(
        tmp_path,
        """
        def test_fake_stack_end_to_end(stack_ready) -> None:
            assert stack_ready
        """,
    )

    problems = GENERATOR.supported_stack_e2e_test_problems(manifest, tests_root=tmp_path)

    assert problems, "a skipping conftest fixture used by the test must reject it"


def test_supported_stack_e2e_gate_rejects_conftest_autouse_fixture_skip(tmp_path: Path) -> None:
    manifest = _e2e_manifest()
    (tmp_path / "conftest.py").write_text(
        textwrap.dedent(
            """
            import pytest


            @pytest.fixture(autouse=True)
            def stack_ready() -> None:
                pytest.skip("later")
            """
        ).lstrip("\n"),
        encoding="utf-8",
    )
    _write_test_module(
        tmp_path,
        """
        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    )

    problems = GENERATOR.supported_stack_e2e_test_problems(manifest, tests_root=tmp_path)

    assert problems, "an autouse skipping conftest fixture must reject the module's tests"


def test_supported_stack_e2e_gate_rejects_cross_conftest_fixture_chain(tmp_path: Path) -> None:
    manifest = _e2e_manifest()
    (tmp_path / "conftest.py").write_text(
        textwrap.dedent(
            """
            import pytest


            @pytest.fixture
            def parent_dep() -> None:
                pytest.skip("later")
            """
        ).lstrip("\n"),
        encoding="utf-8",
    )
    subdir = tmp_path / "sub"
    subdir.mkdir()
    (subdir / "conftest.py").write_text(
        textwrap.dedent(
            """
            import pytest


            @pytest.fixture
            def stack_ready(parent_dep) -> bool:
                return True
            """
        ).lstrip("\n"),
        encoding="utf-8",
    )
    _write_test_module(
        subdir,
        """
        def test_fake_stack_end_to_end(stack_ready) -> None:
            assert stack_ready
        """,
    )

    problems = GENERATOR.supported_stack_e2e_test_problems(manifest, tests_root=tmp_path)

    assert problems, "a fixture chain across ancestor conftest files must reject the test"


def test_supported_stack_e2e_gate_rejects_cross_conftest_getfixturevalue_chain(tmp_path: Path) -> None:
    manifest = _e2e_manifest()
    (tmp_path / "conftest.py").write_text(
        textwrap.dedent(
            """
            import pytest


            @pytest.fixture
            def parent_dep() -> None:
                pytest.skip("later")
            """
        ).lstrip("\n"),
        encoding="utf-8",
    )
    subdir = tmp_path / "sub"
    subdir.mkdir()
    (subdir / "conftest.py").write_text(
        textwrap.dedent(
            """
            import pytest


            @pytest.fixture
            def stack_ready(request) -> bool:
                request.getfixturevalue("parent_dep")
                return True
            """
        ).lstrip("\n"),
        encoding="utf-8",
    )
    _write_test_module(
        subdir,
        """
        def test_fake_stack_end_to_end(stack_ready) -> None:
            assert stack_ready
        """,
    )

    problems = GENERATOR.supported_stack_e2e_test_problems(manifest, tests_root=tmp_path)

    assert problems, "a getfixturevalue chain across ancestor conftest files must reject the test"


_BINDING_MUTATION_SOURCES: tuple[tuple[str, str], ...] = (
    (
        "rebound_to_non_function",
        """
        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1

        test_fake_stack_end_to_end = "not a test"
        """,
    ),
    (
        "deleted",
        """
        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1

        del test_fake_stack_end_to_end
        """,
    ),
    (
        "deleted_tuple_target",
        """
        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1

        del (test_fake_stack_end_to_end,)
        """,
    ),
    (
        "deleted_list_target",
        """
        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1

        del [test_fake_stack_end_to_end]
        """,
    ),
    (
        "shadowed_by_class",
        """
        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1

        class test_fake_stack_end_to_end:
            pass
        """,
    ),
    (
        "shadowed_by_conditional_definition",
        """
        import pytest

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1

        if True:
            def test_fake_stack_end_to_end() -> None:
                pytest.skip("later")
        """,
    ),
    (
        "rebound_by_tuple_unpacking",
        """
        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1

        test_fake_stack_end_to_end, extra = (None, 1)
        """,
    ),
    (
        "rebound_by_walrus",
        """
        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1

        if (test_fake_stack_end_to_end := None):
            pass
        """,
    ),
    (
        "shadowed_by_star_import",
        """
        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1

        from helpers import *
        """,
    ),
    (
        "rebound_by_for_target",
        """
        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1

        for test_fake_stack_end_to_end in [None]:
            pass
        """,
    ),
    (
        "rebound_by_with_target",
        """
        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1

        with _ctx() as test_fake_stack_end_to_end:
            pass
        """,
    ),
    (
        "rebound_by_starred_assignment_target",
        """
        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1

        *test_fake_stack_end_to_end, = [None]
        """,
    ),
    (
        "rebound_by_starred_for_target",
        """
        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1

        for *test_fake_stack_end_to_end, in [[None]]:
            pass
        """,
    ),
    (
        "rebound_by_starred_with_target",
        """
        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1

        with _ctx() as (a, *test_fake_stack_end_to_end):
            pass
        """,
    ),
    (
        "rebound_by_except_target",
        """
        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1

        try:
            pass
        except ValueError as test_fake_stack_end_to_end:
            pass
        """,
    ),
    (
        "rebound_by_global_helper",
        """
        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1


        def _nuke() -> None:
            global test_fake_stack_end_to_end
            test_fake_stack_end_to_end = None
        """,
    ),
)


@pytest.mark.parametrize(
    ("label", "source"),
    _BINDING_MUTATION_SOURCES,
    ids=[label for label, _ in _BINDING_MUTATION_SOURCES],
)
def test_supported_stack_e2e_gate_resolves_effective_module_binding(tmp_path: Path, label: str, source: str) -> None:
    manifest = _e2e_manifest()
    _write_test_module(tmp_path, source)

    problems = GENERATOR.supported_stack_e2e_test_problems(manifest, tests_root=tmp_path)

    assert problems, f"binding mutation {label!r} must not keep a test accepted"


def test_supported_stack_e2e_gate_accepts_redefinition_after_dunder_test_false(tmp_path: Path) -> None:
    manifest = _e2e_manifest()
    _write_test_module(
        tmp_path,
        """
        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1

        test_fake_stack_end_to_end.__test__ = False

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    )

    assert not GENERATOR.supported_stack_e2e_test_problems(manifest, tests_root=tmp_path)


def test_supported_stack_e2e_gate_accepts_truthy_dunder_test_assignment(tmp_path: Path) -> None:
    manifest = _e2e_manifest()
    _write_test_module(
        tmp_path,
        """
        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1

        test_fake_stack_end_to_end.__test__ = True
        """,
    )

    assert not GENERATOR.supported_stack_e2e_test_problems(manifest, tests_root=tmp_path)


_MODULE_COLLECTION_HIDING_SOURCES: tuple[tuple[str, str], ...] = (
    (
        "module_dunder_test_false",
        """
        __test__ = False

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "module_assign_setattr_dunder_test_false",
        """
        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1

        _ = setattr(test_fake_stack_end_to_end, "__test__", False)
        """,
    ),
    (
        "classdef_base_setattr_dunder_test_false",
        """
        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1

        class Helper(setattr(test_fake_stack_end_to_end, "__test__", False) or object):
            pass
        """,
    ),
    (
        "module_dunder_test_falsy_alias",
        """
        flag = False
        __test__ = flag

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "module_dunder_test_falsy_alias_chain",
        """
        flag = 0
        alias = flag
        __test__ = alias

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "test_attribute_dunder_test_falsy_alias",
        """
        flag = False

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1

        test_fake_stack_end_to_end.__test__ = flag
        """,
    ),
    (
        "setattr_dunder_test_falsy_alias",
        """
        flag = False

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1

        setattr(test_fake_stack_end_to_end, "__test__", flag)
        """,
    ),
    (
        "module_global_helper_hides_collection",
        """
        def hide() -> None:
            global __test__
            __test__ = False

        hide()

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "module_global_helper_falsy_alias",
        """
        def hide() -> None:
            global __test__
            flag = False
            __test__ = flag

        hide()

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "module_dunder_test_unpacked_tuple_assignment",
        """
        __test__, x = False, True

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "module_dunder_test_unpacked_list_assignment",
        """
        [__test__, x] = [False, True]

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "module_dunder_test_unpacked_falsy_alias",
        """
        flag = False
        __test__, x = flag, True

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "module_dunder_test_unpacked_starred_rhs_prefix",
        """
        __test__, x = *[False], True

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "module_dunder_test_unpacked_starred_rhs_suffix",
        """
        *_, __test__ = True, *[False]

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "test_attribute_dunder_test_unpacked_starred_rhs",
        """
        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1

        a, test_fake_stack_end_to_end.__test__, b = *[1, False], 2
        """,
    ),
    (
        "module_dunder_test_conditional_expression",
        """
        __test__ = False if True else True

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
    (
        "test_attribute_dunder_test_unpacked_assignment",
        """
        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1

        a, test_fake_stack_end_to_end.__test__, b = 1, False, 2
        """,
    ),
    (
        "module_global_helper_unpacked_assignment",
        """
        def hide() -> None:
            global __test__
            __test__, x = False, True

        hide()

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    ),
)


@pytest.mark.parametrize(
    ("label", "source"),
    _MODULE_COLLECTION_HIDING_SOURCES,
    ids=[label for label, _ in _MODULE_COLLECTION_HIDING_SOURCES],
)
def test_supported_stack_e2e_gate_rejects_module_collection_hiding(tmp_path: Path, label: str, source: str) -> None:
    manifest = _e2e_manifest()
    _write_test_module(tmp_path, source)

    problems = GENERATOR.supported_stack_e2e_test_problems(manifest, tests_root=tmp_path)

    assert problems, f"collection-hiding form {label!r} must be rejected"


def test_supported_stack_e2e_gate_accepts_non_skipping_loop_target_aliases(tmp_path: Path) -> None:
    manifest = _e2e_manifest()
    _write_test_module(
        tmp_path,
        """
        CHECK = str

        for prepare in [print]:
            prepare("ok")

        def double(value: int) -> int:
            return value * 2

        def test_fake_stack_end_to_end() -> None:
            for transform in [double]:
                assert transform(2) == 4
            for convert in [CHECK]:
                assert convert(2) == "2"
            assert 1 == 1
        """,
    )

    assert not GENERATOR.supported_stack_e2e_test_problems(manifest, tests_root=tmp_path)


def test_supported_stack_e2e_gate_accepts_non_skip_starred_targets(tmp_path: Path) -> None:
    manifest = _e2e_manifest()
    _write_test_module(
        tmp_path,
        """
        *other_assignment, = [None]

        for *other_loop, in [[None]]:
            pass

        with _ctx() as (first, *other_with):
            pass

        def test_fake_stack_end_to_end() -> None:
            for *items, in [[1]]:
                assert items == [1]
            assert 1 == 1
        """,
    )

    assert not GENERATOR.supported_stack_e2e_test_problems(manifest, tests_root=tmp_path)


def test_supported_stack_e2e_gate_accepts_documented_boundary_unresolved_starred_usefixtures(tmp_path: Path) -> None:
    manifest = _e2e_manifest()
    _write_test_module(
        tmp_path,
        """
        import pytest

        @pytest.fixture
        def skip_fixture():
            pytest.skip("later")

        def fixture_names():
            return ["skip_fixture"]

        @pytest.mark.usefixtures(*fixture_names())
        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    )

    assert not GENERATOR.supported_stack_e2e_test_problems(manifest, tests_root=tmp_path)


def test_supported_stack_e2e_gate_accepts_truthy_dunder_test_alias_and_truthy_global_helper(tmp_path: Path) -> None:
    manifest = _e2e_manifest()
    _write_test_module(
        tmp_path,
        """
        flag = True
        __test__ = flag

        def show() -> None:
            global __test__
            __test__ = True

        show()

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1

        test_fake_stack_end_to_end.__test__ = flag
        """,
    )

    assert not GENERATOR.supported_stack_e2e_test_problems(manifest, tests_root=tmp_path)


def test_supported_stack_e2e_gate_accepts_documented_boundary_computed_falsy_dunder_test(tmp_path: Path) -> None:
    manifest = _e2e_manifest()
    _write_test_module(
        tmp_path,
        """
        flag = bool(0)
        __test__ = flag

        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    )

    assert not GENERATOR.supported_stack_e2e_test_problems(manifest, tests_root=tmp_path)


def test_supported_stack_e2e_gate_accepts_non_skip_loop_lambda_helper_and_module_test_true(tmp_path: Path) -> None:
    manifest = _e2e_manifest()
    _write_test_module(
        tmp_path,
        """
        import pytest

        __test__ = True
        pytestmark = []
        for mark in [pytest.mark.slow]:
            pytestmark.append(mark)

        def apply(fn):
            return fn()

        def mutate_with(fn):
            pytestmark.append(fn())

        pytestmark.extend(apply(lambda: [pytest.mark.slow]))
        mutate_with(lambda: pytest.mark.slow)

        @pytest.fixture
        def slow_fixture():
            return 1

        marker = pytest.mark.usefixtures("slow_fixture")
        pytestmark.append(marker)

        def test_fake_stack_end_to_end(slow_fixture) -> None:
            assert slow_fixture == 1
        """,
    )

    assert not GENERATOR.supported_stack_e2e_test_problems(manifest, tests_root=tmp_path)


def test_supported_stack_e2e_gate_accepts_redefinition_after_skipped_definition(tmp_path: Path) -> None:
    manifest = _e2e_manifest()
    _write_test_module(
        tmp_path,
        """
        import pytest

        def test_fake_stack_end_to_end() -> None:
            pytest.skip("later")

        def test_fake_stack_end_to_end() -> None:
            stack = "fake-stack"
            assert stack == "fake-stack"
        """,
    )

    assert not GENERATOR.supported_stack_e2e_test_problems(manifest, tests_root=tmp_path)


def test_supported_stack_e2e_gate_accepts_lambda_local_walrus(tmp_path: Path) -> None:
    manifest = _e2e_manifest()
    _write_test_module(
        tmp_path,
        """
        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1

        _LAMBDA = lambda: (test_fake_stack_end_to_end := None)
        """,
    )

    assert not GENERATOR.supported_stack_e2e_test_problems(manifest, tests_root=tmp_path)


def test_supported_stack_e2e_gate_accepts_nested_function_local_assignment(tmp_path: Path) -> None:
    manifest = _e2e_manifest()
    _write_test_module(
        tmp_path,
        """
        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1


        def _outer() -> None:
            def _inner() -> None:
                test_fake_stack_end_to_end = None

            _inner()
        """,
    )

    assert not GENERATOR.supported_stack_e2e_test_problems(manifest, tests_root=tmp_path)


def test_supported_stack_e2e_gate_rejects_import_shadowed_test(tmp_path: Path) -> None:
    manifest = _e2e_manifest()
    (tmp_path / "helpers.py").write_text(
        textwrap.dedent(
            """
            import pytest


            def test_fake_stack_end_to_end() -> None:
                pytest.skip("later")
            """
        ).lstrip("\n"),
        encoding="utf-8",
    )
    _write_test_module(
        tmp_path,
        """
        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1

        from helpers import test_fake_stack_end_to_end
        """,
    )

    problems = GENERATOR.supported_stack_e2e_test_problems(manifest, tests_root=tmp_path)

    assert problems, "an import shadowing the test must remove the earlier definition"


def test_supported_stack_e2e_gate_rejects_reverse_cross_conftest_fixture_chain(tmp_path: Path) -> None:
    manifest = _e2e_manifest()
    (tmp_path / "conftest.py").write_text(
        textwrap.dedent(
            """
            import pytest


            @pytest.fixture
            def root_fixture(child_dep) -> bool:
                return True
            """
        ).lstrip("\n"),
        encoding="utf-8",
    )
    subdir = tmp_path / "sub"
    subdir.mkdir()
    (subdir / "conftest.py").write_text(
        textwrap.dedent(
            """
            import pytest


            @pytest.fixture
            def child_dep() -> None:
                pytest.skip("later")
            """
        ).lstrip("\n"),
        encoding="utf-8",
    )
    _write_test_module(
        subdir,
        """
        def test_fake_stack_end_to_end(root_fixture) -> None:
            assert root_fixture
        """,
    )

    problems = GENERATOR.supported_stack_e2e_test_problems(manifest, tests_root=tmp_path)

    assert problems, "a root conftest fixture depending on a child conftest skipping fixture must reject the test"


def test_supported_stack_e2e_gate_rejects_reverse_cross_conftest_autouse_chain(tmp_path: Path) -> None:
    manifest = _e2e_manifest()
    (tmp_path / "conftest.py").write_text(
        textwrap.dedent(
            """
            import pytest


            @pytest.fixture(autouse=True)
            def root_fixture(child_dep) -> bool:
                return True
            """
        ).lstrip("\n"),
        encoding="utf-8",
    )
    subdir = tmp_path / "sub"
    subdir.mkdir()
    (subdir / "conftest.py").write_text(
        textwrap.dedent(
            """
            import pytest


            @pytest.fixture
            def child_dep() -> None:
                pytest.skip("later")
            """
        ).lstrip("\n"),
        encoding="utf-8",
    )
    _write_test_module(
        subdir,
        """
        def test_fake_stack_end_to_end() -> None:
            assert 1 == 1
        """,
    )

    problems = GENERATOR.supported_stack_e2e_test_problems(manifest, tests_root=tmp_path)

    assert problems, "an autouse root conftest fixture depending on a child skipping fixture must reject the test"


_UNCOLLECTABLE_MODULE_LEVEL_SOURCES: tuple[tuple[str, str], ...] = (
    (
        "nested_in_function",
        """
        def _outer() -> None:
            def test_fake_stack_end_to_end() -> None:
                assert 1 == 1
        """,
    ),
    (
        "method_on_class",
        """
        class TestStack:
            def test_fake_stack_end_to_end(self) -> None:
                assert 1 == 1
        """,
    ),
)


@pytest.mark.parametrize(
    ("label", "source"),
    _UNCOLLECTABLE_MODULE_LEVEL_SOURCES,
    ids=[label for label, _ in _UNCOLLECTABLE_MODULE_LEVEL_SOURCES],
)
def test_supported_stack_e2e_gate_requires_module_level_test_function(tmp_path: Path, label: str, source: str) -> None:
    manifest = _e2e_manifest()
    _write_test_module(tmp_path, source)

    problems = GENERATOR.supported_stack_e2e_test_problems(manifest, tests_root=tmp_path)

    assert problems, f"uncollectable test shape {label!r} must be rejected"


_NON_DEDICATED_SOURCES: tuple[tuple[str, str, str], ...] = (
    (
        "comment_only",
        """
        # fake-stack end to end
        def test_end_to_end() -> None:
            assert 1 == 1
        """,
        "test_end_to_end",
    ),
    (
        "body_only",
        """
        def test_end_to_end() -> None:
            stack = "fake-stack"
            assert stack == "fake-stack"
        """,
        "test_end_to_end",
    ),
    (
        "pass_only",
        """
        def test_fake_stack_end_to_end() -> None:
            pass
        """,
        "test_fake_stack_end_to_end",
    ),
    (
        "docstring_only",
        """
        def test_fake_stack_end_to_end() -> None:
            \"\"\"fake-stack end to end\"\"\"
        """,
        "test_fake_stack_end_to_end",
    ),
    (
        "ellipsis_only",
        """
        def test_fake_stack_end_to_end() -> None:
            ...
        """,
        "test_fake_stack_end_to_end",
    ),
    (
        "print_only",
        """
        def test_fake_stack_end_to_end() -> None:
            print("fake-stack")
        """,
        "test_fake_stack_end_to_end",
    ),
    (
        "builtins_print_only",
        """
        import builtins

        def test_fake_stack_end_to_end() -> None:
            builtins.print("fake-stack")
        """,
        "test_fake_stack_end_to_end",
    ),
    (
        "assignment_only",
        """
        def test_fake_stack_end_to_end() -> None:
            stack = "fake-stack"
        """,
        "test_fake_stack_end_to_end",
    ),
)


@pytest.mark.parametrize(
    ("label", "source", "cited_name"),
    _NON_DEDICATED_SOURCES,
    ids=[label for label, _, _ in _NON_DEDICATED_SOURCES],
)
def test_supported_stack_e2e_gate_rejects_non_genuine_or_no_op_tests(tmp_path: Path, label: str, source: str, cited_name: str) -> None:
    manifest = _e2e_manifest(evidence=f"verified by {cited_name}")
    _write_test_module(tmp_path, source)

    problems = GENERATOR.supported_stack_e2e_test_problems(manifest, tests_root=tmp_path)

    assert problems, f"non-dedicated test shape {label!r} must be rejected"


def test_supported_stack_e2e_gate_rejects_one_test_shared_across_two_stacks(tmp_path: Path) -> None:
    data = _manifest_data()
    _append_supported_stack(data, stack_id="fake", proof_cell_id="fake-base")
    _append_supported_stack(
        data,
        stack_id="fake-stack",
        proof_cell_id="fake-stack-base",
        evidence="verified by test_fake_stack_end_to_end",
        demote_existing=False,
    )
    manifest = validate_manifest_data(data)
    _write_test_module(
        tmp_path,
        """
        def test_fake_stack_end_to_end() -> None:
            stack = "fake-stack"
            assert stack == "fake-stack"
        """,
    )

    problems = GENERATOR.supported_stack_e2e_test_problems(manifest, tests_root=tmp_path)

    assert len(problems) == 2, f"both stacks must be rejected when one test matches both, got {problems!r}"
    for problem in problems:
        assert "shared across stacks" in problem


def test_supported_stack_e2e_gate_rejects_cross_stack_evidence_reuse(tmp_path: Path) -> None:
    data = _manifest_data()
    _append_supported_stack(data, stack_id="fake-stack", evidence="verified by test_fake_stack_end_to_end")
    _append_supported_stack(
        data,
        stack_id="other-stack",
        proof_cell_id="other-stack-base",
        evidence="verified by test_fake_stack_end_to_end",
        demote_existing=False,
    )
    manifest = validate_manifest_data(data)
    _write_test_module(
        tmp_path,
        """
        def test_fake_stack_end_to_end() -> None:
            stack = "fake-stack"
            assert stack == "fake-stack"
        """,
    )

    problems = GENERATOR.supported_stack_e2e_test_problems(manifest, tests_root=tmp_path)

    assert len(problems) == 1, f"only the stack without its own test must be rejected, got {problems!r}"
    assert "other-stack" in problems[0]


def test_supported_stack_e2e_gate_accepts_one_dedicated_test_per_stack(tmp_path: Path) -> None:
    data = _manifest_data()
    _append_supported_stack(data, stack_id="fake-stack", evidence="verified by test_fake_stack_end_to_end")
    _append_supported_stack(
        data,
        stack_id="other-stack",
        proof_cell_id="other-stack-base",
        evidence="verified by test_other_stack_end_to_end",
        demote_existing=False,
    )
    manifest = validate_manifest_data(data)
    _write_test_module(
        tmp_path,
        """
        def test_fake_stack_end_to_end() -> None:
            stack = "fake-stack"
            assert stack == "fake-stack"

        def test_other_stack_end_to_end() -> None:
            stack = "other-stack"
            assert stack == "other-stack"
        """,
    )

    assert not GENERATOR.supported_stack_e2e_test_problems(manifest, tests_root=tmp_path)


def test_generated_block_renders_empty_proof_cells_state() -> None:
    data = _manifest_data()
    data["proof_cells"] = []
    for stack in data["supported_stacks"]:
        stack["status"] = "planned"
        stack["proof_cell"] = None
        stack["pending_reason"] = "no proof cell declared"
        _demote_stack_compatibility(data, stack["id"], "no proof cell declared")
    data["ci_matrix"]["base_cell"]["id"] = "beta-reference-stack-base"

    rendered = render_generated_block(validate_manifest_data(data))

    assert "No proof cells are declared yet." in rendered


def test_supported_stack_rejects_an_unknown_proof_cell() -> None:
    data = _manifest_data()
    _promote_stack(data)
    data["supported_stacks"][0]["proof_cell"] = "missing-proof-cell"

    with pytest.raises(VersionManifestError, match="is not a declared passing proof cell"):
        validate_manifest_data(data)
