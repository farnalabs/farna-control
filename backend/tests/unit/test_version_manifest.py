"""Unit tests for the pinned version manifest and its generated tables."""

from __future__ import annotations

import copy
import importlib.util
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

import farna.version_manifest as version_manifest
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
    stack["proof_cell"] = "base end-to-end cell"
    stack["pending_reason"] = None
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
        if line.startswith("| Control plane |"):
            edited = line.replace(" | present |", " | edited |")
            assert edited != line, "the Control plane row no longer contains its present status cell"
            lines[index] = edited
            suffix = "\n" if text.endswith("\n") else ""
            return "\n".join(lines) + suffix
    raise AssertionError("generated tables do not contain the Control plane row")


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


@pytest.mark.parametrize("raw", ["latest", ">=3.12", "^3.12", "3.x", "3.12*", "  "])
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
    supported_section, _, remainder = rendered.partition("### Declared stack tuples not yet supported")
    declared_section, _, remainder = remainder.partition("### Component inventory")
    components_section, _, remainder = remainder.partition("### Adapter capability manifests")
    capabilities_section, _, deltas_section = remainder.partition("### Capability deltas")

    assert "Python with uv and pytest" in supported_section
    assert "3.12.4" in supported_section
    assert "TypeScript with pnpm and vitest" in declared_section
    assert "planned" in declared_section
    assert "sha256:" + "b" * 64 in components_section
    assert "source: backend/pyproject.toml [project].version" in components_section
    assert "note with \\| pipe" in components_section
    assert "Farna Router gateway" in components_section
    assert "MIT (wrapped gateway); BUSL-1.1 (wrapper)" in components_section
    assert "Enforcement sidecar" in components_section
    assert "| sidecar pending |" in components_section
    assert "conformance case 1" in capabilities_section
    assert "| tracker | github | 1.0 | - | - | pending | conformance proof not recorded yet |" in capabilities_section
    assert "| runtime | local_docker | workspace_exec | optional |" in deltas_section


def test_generated_block_renders_empty_states_and_all_supported_state() -> None:
    data = _manifest_data()
    for index, stack in enumerate(data["supported_stacks"]):
        stack["status"] = "not_yet_supported" if index == 0 else "planned"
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


def test_generated_tables_escape_pipes_in_stack_ids() -> None:
    data = _manifest_data()
    data["supported_stacks"][1]["id"] = "typescript|pnpm"
    manifest = validate_manifest_data(data)

    rendered = render_generated_block(manifest)

    assert "typescript\\|pnpm" in rendered


def test_generated_tables_escape_backslashes_before_pipes() -> None:
    data = _manifest_data()
    data["supported_stacks"][1]["id"] = "typescript\\|pnpm"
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
    bindings = {binding.port: binding for binding in manifest.bindings}
    assert set(bindings) == {"tracker", "source_host"}
    assert bindings["tracker"].adapter == "linear"
    assert bindings["tracker"].role == "beta_proof"
    assert bindings["tracker"].contract_version == "1.0"
    assert bindings["source_host"].adapter == "github"
    assert bindings["source_host"].role == "beta_proof"
    assert bindings["source_host"].contract_version == "1.0"
    capabilities = {entry.port: entry for entry in manifest.capabilities}
    assert capabilities["tracker"].status == "supported"
    assert capabilities["source_host"].status == "supported"


def test_manifest_requires_beta_proof_tracker_and_source_host_bindings() -> None:
    data = _manifest_data()
    data["bindings"] = [binding for binding in data["bindings"] if binding["port"] != "source_host"]

    with pytest.raises(VersionManifestError, match="must name the Beta proof binding"):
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


def test_generated_block_renders_beta_proof_bindings_and_capability_delta() -> None:
    manifest = load_manifest()
    rendered = render_generated_block(manifest)

    assert "### Beta proof bindings" in rendered
    assert "| beta_proof | tracker | linear | 1.0 |" in rendered
    assert "| beta_proof | source_host | github | 1.0 |" in rendered
    assert "| tracker | linear | work_item.list | optional |" in rendered
    assert "conformance-kit:tracker:" in rendered
    assert "conformance-kit:source_host:" in rendered
