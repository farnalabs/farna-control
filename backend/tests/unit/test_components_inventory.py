"""Unit tests for the generated Components inventory (COMP-01, COMP-02, COMP-04, COMP-05)."""

from __future__ import annotations

import copy
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from farna.components_inventory import (
    CURATORIAL_HEALTH_SIGNAL,
    ComponentsInventory,
    ComponentsInventoryError,
    build_components_inventory,
    inventory_problems,
    load_generated_components_inventory,
    render_components_inventory,
    write_components_inventory,
)
from farna.version_manifest import VersionManifestError, load_manifest, validate_manifest_data

REPO_ROOT = next(parent for parent in Path(__file__).resolve().parents if (parent / "scripts" / "generate_version_manifest_tables.py").exists())
MANIFEST_PATH = REPO_ROOT / "backend" / "src" / "farna" / "version_manifest" / "manifest.yaml"
GENERATOR_PATH = REPO_ROOT / "scripts" / "generate_components_inventory.py"


def _load_generator():
    spec = importlib.util.spec_from_file_location("generate_components_inventory_under_test", GENERATOR_PATH)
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


def _seeded_manifest_data() -> dict[str, Any]:
    data = _manifest_data()
    components = {entry["id"]: entry for entry in data["components"]}
    components["control_plane"]["version"] = "9.9.9"
    components["control_plane"]["version_source"] = None
    components["control_plane"]["digest"] = "sha256:" + "a" * 64
    components["control_plane"]["licence"] = "BUSL-1.1"
    components["worker"]["version_source"] = None
    components["worker"]["digest"] = "sha256:" + "d" * 64
    components["queue"]["licence"] = "AGPLv3 / RSALv2 / SSPLv1"
    data["capability_deltas"][0]["reason"] = "The tracker is addressed by issue reference and does not list work items."
    data["capability_deltas"][0]["effect"] = "The run proceeds without work-item listing; ticket read, link and write remain available."
    data["capability_deltas"].append(
        {
            "port": "tracker",
            "adapter": "linear",
            "capability": "ticket.write",
            "requirement": "required",
            "reason": "The seeded installation does not permit ticket writes.",
            "effect": "Ticket write paths are refused and the run stops before writing.",
        },
    )
    return data


def test_seeded_manifest_inventory_records_every_component_field_from_the_version_manifest() -> None:
    seeded = validate_manifest_data(_seeded_manifest_data())

    inventory = build_components_inventory(seeded)

    assert inventory.schema_version == 3
    assert inventory.reference_stack.id == "beta-reference-stack"
    assert inventory.reference_stack.name == "Beta reference stack"
    assert inventory.reference_stack.version == "1.0.0"
    assert inventory.reference_stack.stack_tuple == "python-uv-pytest"
    assert [tuple.id for tuple in inventory.supported_stack_tuples] == ["typescript-pnpm-vitest"]
    assert [tuple.id for tuple in inventory.declared_stack_tuples] == ["python-uv-pytest"]
    supported = inventory.supported_stack_tuples[0]
    assert supported.versions["language"] == "6.0.2"
    assert supported.proof_cell == "typescript-pnpm-vitest-base"
    assert supported.support_window is not None
    declared = inventory.declared_stack_tuples[0]
    assert declared.status == "not_yet_supported"
    assert declared.pending_reason is not None

    components = {component.id: component for component in inventory.components}
    assert len(inventory.components) == 8
    application = components["control_plane"]
    assert application.name == "Farna Control application"
    assert application.status == "present"
    assert application.version == "9.9.9"
    assert application.digest == "sha256:" + "a" * 64
    assert application.digest_pinned is True
    assert application.licence == "BUSL-1.1"
    assert len(application.licence_links) == 1
    assert application.licence_links[0].licence == "BUSL-1.1"
    assert application.licence_links[0].url == "https://github.com/farnalabs/farna-control/blob/main/LICENSE"
    assert application.pin_source == "published image ghcr.io/farnalabs/farna-control"
    assert application.curatorial_health.state == "complete"
    assert not application.curatorial_health.reasons
    assert [entry.stack_tuple for entry in application.compatibility] == ["python-uv-pytest", "typescript-pnpm-vitest"]
    python_declaration = application.compatibility[0]
    assert python_declaration.stack_name == "Python with uv and pytest"
    assert python_declaration.stack_status == "not_yet_supported"
    assert python_declaration.stack_versions["language"] == "3.12.4"
    assert python_declaration.status == "incompatible"
    assert python_declaration.compatible is False
    assert not python_declaration.versions
    assert "stack tuple is not supported yet" in (python_declaration.reason or "")
    assert python_declaration.reference == "version_manifest.components.control_plane.compatibility:python-uv-pytest"
    typescript_declaration = application.compatibility[1]
    assert typescript_declaration.stack_name == "TypeScript with pnpm and vitest"
    assert typescript_declaration.stack_status == "supported"
    assert typescript_declaration.versions == ("6.0.2",)
    assert typescript_declaration.compatible is True

    worker = components["worker"]
    assert worker.digest_pinned is True
    assert worker.curatorial_health.state == "needs_attention"
    assert "version is not recorded" in worker.curatorial_health.reasons

    queue = components["queue"]
    assert queue.digest is None
    assert queue.digest_pinned is False
    assert queue.licence == "AGPLv3 / RSALv2 / SSPLv1"
    assert queue.licence_links[0].url == "https://redis.io/legal/licenses/"
    assert queue.curatorial_health.state == "needs_attention"
    assert "image digest is not pinned" in queue.curatorial_health.reasons
    assert "curator note recorded" in queue.curatorial_health.reasons
    assert [entry.compatible for entry in queue.compatibility] == [False, False]
    assert queue.compatibility[0].status == "incompatible"
    assert "licence policy blocks the Redis 8 queue" in (queue.compatibility[0].reason or "")
    assert not queue.compatibility[0].versions

    runner = components["runner_service"]
    assert runner.status == "pending"
    assert runner.pending_reason is not None
    assert runner.curatorial_health.state == "pending"
    assert runner.curatorial_health.reasons == (runner.pending_reason,)

    router = components["farna_router"]
    assert router.name == "Farna Router gateway"
    assert "MIT" in router.licence
    assert "BUSL-1.1" in router.licence
    assert [link.licence for link in router.licence_links] == ["MIT (wrapped gateway)", "BUSL-1.1 (wrapper)"]
    assert [link.url for link in router.licence_links] == [
        "https://opensource.org/license/mit",
        "https://github.com/farnalabs/farna-control/blob/main/LICENSE",
    ]
    assert router.digest_pinned is False
    assert router.curatorial_health.state == "pending"
    assert router.curatorial_health.reasons == (router.pending_reason,)
    assert [entry.stack_tuple for entry in router.compatibility] == ["python-uv-pytest", "typescript-pnpm-vitest"]
    assert router.compatibility[0].reference == "version_manifest.farna_router.compatibility:python-uv-pytest"
    assert "router gateway is not bundled yet" in (router.compatibility[0].reason or "")

    assert len(inventory.capability_deltas) == 3
    optional_delta = inventory.capability_deltas[0]
    assert optional_delta.port == "tracker"
    assert optional_delta.contract_version == "1.0"
    assert optional_delta.adapter_identifier == "linear"
    assert optional_delta.adapter_version == "1"
    assert optional_delta.capability == "work_item.list"
    assert optional_delta.requirement == "optional"
    assert optional_delta.reason == "The tracker is addressed by issue reference and does not list work items."
    assert optional_delta.effect == "The run proceeds without work-item listing; ticket read, link and write remain available."
    assert optional_delta.reference == "version_manifest.capability_deltas:tracker:linear:work_item.list"
    assert optional_delta.source_identity == "linear tracker"

    assert inventory.capability_deltas[1].adapter_identifier == "jira"
    required_delta = inventory.capability_deltas[2]
    assert required_delta.capability == "ticket.write"
    assert required_delta.requirement == "required"
    assert required_delta.source_identity == "linear tracker"


@pytest.mark.parametrize(
    ("field", "blank"),
    [
        ("capability", "   "),
        ("reason", ""),
        ("effect", "  "),
        ("adapter", " "),
    ],
)
def test_components_inventory_rejects_a_blank_capability_delta_field(field: str, blank: str) -> None:
    manifest = load_manifest()
    broken_delta = manifest.capability_deltas[0].model_copy(update={field: blank})
    broken = manifest.model_copy(update={"capability_deltas": (broken_delta, *manifest.capability_deltas[1:])})

    with pytest.raises(ComponentsInventoryError, match=field):
        build_components_inventory(broken)


def test_components_inventory_rejects_a_delta_without_a_capability_declaration() -> None:
    manifest = load_manifest()
    filtered = tuple(entry for entry in manifest.capabilities if entry.adapter != "linear")
    broken = manifest.model_copy(update={"capabilities": filtered})

    with pytest.raises(ComponentsInventoryError, match="no capability declaration records it"):
        build_components_inventory(broken)


def test_components_inventory_rejects_a_delta_with_an_unknown_requirement() -> None:
    manifest = load_manifest()
    broken_delta = manifest.capability_deltas[0].model_copy(update={"requirement": "sometimes"})
    broken = manifest.model_copy(update={"capability_deltas": (broken_delta, *manifest.capability_deltas[1:])})

    with pytest.raises(ComponentsInventoryError, match="must be 'required' or 'optional'"):
        build_components_inventory(broken)


@pytest.mark.parametrize(
    ("url", "message"),
    [
        ("  ", "must record a licence or notices link"),
        ("https://example.com/a b", "must not contain whitespace"),
        ("https://example.com\\evil.com", "must not contain a backslash"),
        ("javascript:alert(1)", "must be an https URL"),
        ("http://example.com/licence", "must be an https URL"),
    ],
)
def test_components_inventory_rejects_an_unusable_licence_link(url: str, message: str) -> None:
    manifest = load_manifest()
    broken_component = manifest.components[0].model_copy(update={"licence_url": url})
    broken = manifest.model_copy(update={"components": (broken_component, *manifest.components[1:])})

    with pytest.raises(ComponentsInventoryError, match=message):
        build_components_inventory(broken)


def test_curatorial_health_is_a_curation_signal_derived_from_the_record() -> None:
    inventory = build_components_inventory()

    assert CURATORIAL_HEALTH_SIGNAL == "curation_only"
    assert inventory.curatorial_health_signal == "curation_only"
    assert "not a readiness assessment" in inventory.curatorial_health_note
    for component in inventory.components:
        assert component.curatorial_health.state in {"complete", "needs_attention", "pending"}
        if component.curatorial_health.state != "complete":
            assert component.curatorial_health.reasons


def test_write_components_inventory_reports_a_write_failure(tmp_path: Path) -> None:
    with pytest.raises(ComponentsInventoryError, match="cannot write components inventory"):
        write_components_inventory(tmp_path)


def test_load_generated_components_inventory_rejects_missing_and_malformed_artifacts(tmp_path: Path) -> None:
    missing = tmp_path / "missing.json"
    with pytest.raises(ComponentsInventoryError, match="cannot read components inventory"):
        load_generated_components_inventory(missing)

    malformed = tmp_path / "malformed.json"
    malformed.write_text("{not json", encoding="utf-8")
    with pytest.raises(ComponentsInventoryError, match="not valid JSON"):
        load_generated_components_inventory(malformed)

    wrong_shape = tmp_path / "wrong-shape.json"
    wrong_shape.write_text(json.dumps({"schema_version": 1}), encoding="utf-8")
    with pytest.raises(ComponentsInventoryError, match="does not match the schema"):
        load_generated_components_inventory(wrong_shape)


def test_load_generated_components_inventory_reads_the_committed_artifact() -> None:
    inventory = load_generated_components_inventory()

    assert inventory.components
    assert inventory.capability_deltas
    assert inventory.reference_stack.stack_tuple == "python-uv-pytest"


def test_components_inventory_records_compatibility_for_every_component_and_declared_stack() -> None:
    manifest = load_manifest()
    inventory = build_components_inventory()

    declared_stacks = [stack.id for stack in manifest.supported_stacks]
    assert [component.id for component in inventory.components] == [*[component.id for component in manifest.components], manifest.farna_router.id]
    for component in inventory.components:
        assert [entry.stack_tuple for entry in component.compatibility] == declared_stacks
        for entry in component.compatibility:
            assert entry.stack_name.strip()
            assert entry.stack_status in {"supported", "not_yet_supported", "planned"}
            assert entry.stack_versions
            assert entry.reference == f"version_manifest.{'farna_router' if component.id == 'farna_router' else f'components.{component.id}'}.compatibility:{entry.stack_tuple}"
            assert entry.provenance == "declared"
            assert entry.field_provenance["stack_tuple"] == "declared"
            assert entry.field_provenance["versions"] == "declared"
            assert entry.field_provenance["compatible"] == "derived"
            assert entry.field_provenance["reference"] == "derived"
            if entry.compatible:
                assert entry.status == "compatible"
                assert entry.stack_status == "supported"
                assert entry.versions
                assert entry.reason is None
            else:
                assert entry.status == "incompatible"
                assert not entry.versions
                assert (entry.reason or "").strip()

    by_id = {component.id: component for component in inventory.components}
    assert by_id["postgres"].compatibility[1].compatible is True
    assert by_id["postgres"].compatibility[0].compatible is False
    assert by_id["postgres"].compatibility[0].stack_status == "not_yet_supported"
    assert by_id["queue"].compatibility[1].compatible is False
    assert "licence policy" in (by_id["queue"].compatibility[1].reason or "")
    assert by_id["runner_service"].compatibility[0].compatible is False


def test_components_inventory_rejects_a_mismatched_supported_and_declared_stack_partition() -> None:
    inventory = build_components_inventory()
    data = inventory.model_dump(mode="json")

    supported_with_unsupported = copy.deepcopy(data)
    supported_with_unsupported["supported_stack_tuples"].append(supported_with_unsupported["declared_stack_tuples"][0])
    with pytest.raises(ValidationError, match="supported_stack_tuples must contain only supported stack tuples"):
        ComponentsInventory.model_validate(supported_with_unsupported)

    declared_with_supported = copy.deepcopy(data)
    declared_with_supported["declared_stack_tuples"].append(declared_with_supported["supported_stack_tuples"][0])
    with pytest.raises(ValidationError, match="declared_stack_tuples must not contain a supported stack tuple"):
        ComponentsInventory.model_validate(declared_with_supported)


def test_loaded_inventory_model_rejects_schema_version_licence_duplicate_and_declaration_invariants(tmp_path: Path) -> None:
    inventory = build_components_inventory()
    base = inventory.model_dump(mode="json")

    def assert_rejected(mutated: dict[str, Any], match: str) -> None:
        with pytest.raises(ValidationError, match=match):
            ComponentsInventory.model_validate(mutated)
        path = tmp_path / "bad-inventory.json"
        path.write_text(json.dumps(mutated), encoding="utf-8")
        with pytest.raises(ComponentsInventoryError, match="does not match the schema"):
            load_generated_components_inventory(path)

    missing_version = copy.deepcopy(base)
    missing_version.pop("schema_version")
    assert_rejected(missing_version, "schema_version")

    wrong_version = copy.deepcopy(base)
    wrong_version["schema_version"] = 2
    assert_rejected(wrong_version, "schema_version")

    bad_url = copy.deepcopy(base)
    bad_url["components"][0]["licence_links"][0]["url"] = "javascript:alert(1)"
    assert_rejected(bad_url, "licence link")

    duplicate_stack = copy.deepcopy(base)
    duplicate_stack["supported_stack_tuples"].append(duplicate_stack["supported_stack_tuples"][0])
    assert_rejected(duplicate_stack, "unique")

    duplicate_declaration = copy.deepcopy(base)
    component_compatibility = duplicate_declaration["components"][0]["compatibility"]
    component_compatibility.append(copy.deepcopy(component_compatibility[0]))
    assert_rejected(duplicate_declaration, "more than once")

    status_mismatch = copy.deepcopy(base)
    status_mismatch["components"][0]["compatibility"][1]["status"] = "incompatible"
    assert_rejected(status_mismatch, "compatible flag must match status")

    compatible_unsupported = copy.deepcopy(base)
    python_declaration = compatible_unsupported["components"][0]["compatibility"][0]
    python_declaration.update({"status": "compatible", "compatible": True, "versions": ["3.12.4"], "reason": None})
    assert_rejected(compatible_unsupported, "must name a supported stack tuple")

    stack_status_mismatch = copy.deepcopy(base)
    stack_status_mismatch["components"][0]["compatibility"][0]["stack_status"] = "supported"
    assert_rejected(stack_status_mismatch, "stack_status must match")

    compatible_without_versions = copy.deepcopy(base)
    compatible_without_versions["components"][0]["compatibility"][1]["versions"] = []
    assert_rejected(compatible_without_versions, "must record at least one declared version")

    compatible_with_reason = copy.deepcopy(base)
    compatible_with_reason["components"][0]["compatibility"][1]["reason"] = "should not be set"
    assert_rejected(compatible_with_reason, "must not record a reason")

    incompatible_with_versions = copy.deepcopy(base)
    incompatible_with_versions["components"][3]["compatibility"][0]["versions"] = ["3.12.4"]
    assert_rejected(incompatible_with_versions, "must not list compatible versions")

    incompatible_without_reason = copy.deepcopy(base)
    incompatible_without_reason["components"][3]["compatibility"][0]["reason"] = None
    assert_rejected(incompatible_without_reason, "must record a reason")

    missing_declaration = copy.deepcopy(base)
    missing_declaration["components"][0]["compatibility"].pop(0)
    assert_rejected(missing_declaration, "must declare compatibility for every declared stack tuple")

    blank_reference = copy.deepcopy(base)
    blank_reference["components"][0]["compatibility"][1]["reference"] = " "
    assert_rejected(blank_reference, "non-empty reference")

    mismatched_stack_versions = copy.deepcopy(base)
    mismatched_stack_versions["components"][0]["compatibility"][1]["stack_versions"]["language"] = "9.9.9"
    assert_rejected(mismatched_stack_versions, "stack_versions must match")

    extra_stack_version_key = copy.deepcopy(base)
    extra_stack_version_key["components"][0]["compatibility"][1]["stack_versions"]["extra"] = "1.0.0"
    assert_rejected(extra_stack_version_key, "stack_versions must match")

    duplicate_component = copy.deepcopy(base)
    duplicate_component["components"].append(copy.deepcopy(duplicate_component["components"][0]))
    assert_rejected(duplicate_component, "component ids must be unique")

    empty_licence = copy.deepcopy(base)
    empty_licence["components"][0]["licence"] = " "
    assert_rejected(empty_licence, "component licence must be non-empty")

    blank_compatible_version = copy.deepcopy(base)
    blank_compatible_version["components"][0]["compatibility"][1]["versions"] = ["  "]
    assert_rejected(blank_compatible_version, "must not record a blank version")

    duplicate_compatible_version = copy.deepcopy(base)
    duplicate_compatible_version["components"][0]["compatibility"][1]["versions"] = ["6.0.2", "6.0.2"]
    assert_rejected(duplicate_compatible_version, "must not repeat a declared version")

    pending_without_reason = copy.deepcopy(base)
    pending_without_reason["components"][3].update({"status": "pending", "pending_reason": None})
    pending_without_reason["components"][3]["curatorial_health"] = {"state": "pending", "reasons": ["pending"]}
    assert_rejected(pending_without_reason, "pending component must record a pending reason")

    pending_with_present_health = copy.deepcopy(base)
    pending_with_present_health["components"][3].update({"status": "pending", "pending_reason": "pending reason"})
    pending_with_present_health["components"][3]["curatorial_health"] = {"state": "complete", "reasons": []}
    assert_rejected(pending_with_present_health, "pending component curatorial health must be pending")

    present_with_pending_health = copy.deepcopy(base)
    present_with_pending_health["components"][0]["curatorial_health"] = {"state": "pending", "reasons": ["pending"]}
    assert_rejected(present_with_pending_health, "present component curatorial health must not be pending")

    mismatched_stack_name = copy.deepcopy(base)
    mismatched_stack_name["components"][0]["compatibility"][1]["stack_name"] = "Other stack"
    assert_rejected(mismatched_stack_name, "stack_name must match")

    blank_stack_id = copy.deepcopy(base)
    blank_stack_id["supported_stack_tuples"][0]["id"] = " "
    assert_rejected(blank_stack_id, "stack tuple id must be non-empty")

    blank_stack_name = copy.deepcopy(base)
    blank_stack_name["supported_stack_tuples"][0]["name"] = " "
    assert_rejected(blank_stack_name, "stack tuple name must be non-empty")

    blank_licence_link_licence = copy.deepcopy(base)
    blank_licence_link_licence["components"][0]["licence_links"][0]["licence"] = " "
    assert_rejected(blank_licence_link_licence, "licence link licence must be non-empty")


def test_components_inventory_rejects_a_component_missing_a_compatibility_declaration() -> None:
    manifest = load_manifest()
    broken_component = manifest.components[0].model_copy(update={"compatibility": ()})
    broken = manifest.model_copy(update={"components": (broken_component, *manifest.components[1:])})

    with pytest.raises(ComponentsInventoryError, match="must declare compatibility for every declared stack tuple"):
        build_components_inventory(broken)


def test_components_inventory_rejects_a_compatibility_declaration_naming_an_unknown_stack() -> None:
    manifest = load_manifest()
    declaration = manifest.components[0].compatibility[0].model_copy(update={"stack_tuple": "rust-cargo"})
    broken_component = manifest.components[0].model_copy(update={"compatibility": (declaration, *manifest.components[0].compatibility[1:])})
    broken = manifest.model_copy(update={"components": (broken_component, *manifest.components[1:])})

    with pytest.raises(ComponentsInventoryError, match="names unknown stack tuple"):
        build_components_inventory(broken)


def test_components_inventory_rejects_an_incompatible_declaration_without_a_reason() -> None:
    manifest = load_manifest()
    queue = next(component for component in manifest.components if component.id == "queue")
    declaration = queue.compatibility[0].model_copy(update={"reason": None})
    broken_queue = queue.model_copy(update={"compatibility": (declaration, *queue.compatibility[1:])})
    broken = manifest.model_copy(update={"components": tuple(broken_queue if component.id == "queue" else component for component in manifest.components)})

    with pytest.raises(ComponentsInventoryError, match="incompatible compatibility declaration"):
        build_components_inventory(broken)


def test_components_inventory_rejects_a_duplicate_compatibility_declaration() -> None:
    manifest = load_manifest()
    component = manifest.components[0]
    broken_component = component.model_copy(update={"compatibility": (*component.compatibility, component.compatibility[0])})
    broken = manifest.model_copy(update={"components": (broken_component, *manifest.components[1:])})

    with pytest.raises(ComponentsInventoryError, match="more than once"):
        build_components_inventory(broken)


@pytest.mark.parametrize(
    ("update", "message"),
    [
        ({"versions": ()}, "must record an exact version"),
        ({"versions": ("",)}, "records a blank version"),
        ({"versions": ("3.12.4", "3.12.4")}, "repeats a version"),
        ({"reason": "why"}, "must not record a reason"),
    ],
)
def test_components_inventory_rejects_an_invalid_compatible_declaration(update: dict[str, Any], message: str) -> None:
    manifest = load_manifest()
    component = manifest.components[0]
    declaration = component.compatibility[1].model_copy(update=update)
    broken_component = component.model_copy(update={"compatibility": (component.compatibility[0], declaration)})
    broken = manifest.model_copy(update={"components": (broken_component, *manifest.components[1:])})

    with pytest.raises(ComponentsInventoryError, match=message):
        build_components_inventory(broken)


def test_components_inventory_rejects_a_compatible_declaration_on_an_unsupported_stack() -> None:
    manifest = load_manifest()
    component = manifest.components[0]
    invalid = component.compatibility[0].model_copy(
        update={"status": "compatible", "compatible": True, "versions": ("3.12.4",), "reason": None, "provenance": "declared"},
    )
    broken_component = component.model_copy(update={"compatibility": (invalid, *component.compatibility[1:])})
    broken = manifest.model_copy(update={"components": (broken_component, *manifest.components[1:])})

    with pytest.raises(ComponentsInventoryError, match="only a supported stack tuple may be declared compatible"):
        build_components_inventory(broken)


def test_components_inventory_rejects_an_incompatible_declaration_listing_versions() -> None:
    manifest = load_manifest()
    queue = next(component for component in manifest.components if component.id == "queue")
    declaration = queue.compatibility[0].model_copy(update={"versions": ("6.0.2",)})
    broken_queue = queue.model_copy(update={"compatibility": (declaration, *queue.compatibility[1:])})
    broken = manifest.model_copy(update={"components": tuple(broken_queue if component.id == "queue" else component for component in manifest.components)})

    with pytest.raises(ComponentsInventoryError, match="must not list compatible versions"):
        build_components_inventory(broken)


def test_licence_url_validation_uses_the_shared_backend_frontend_parity_cases() -> None:
    cases_path = REPO_ROOT / "frontend" / "tests" / "fixtures" / "componentsLicenceUrls.json"
    cases = json.loads(cases_path.read_text(encoding="utf-8"))
    manifest = load_manifest()

    for url in cases["valid"]:
        data = _manifest_data()
        data["components"][0]["licence_url"] = url
        validate_manifest_data(data)
        component = manifest.components[0].model_copy(update={"licence_url": url})
        build_components_inventory(manifest.model_copy(update={"components": (component, *manifest.components[1:])}))

    for url in cases["invalid"]:
        data = _manifest_data()
        data["components"][0]["licence_url"] = url
        with pytest.raises(VersionManifestError):
            validate_manifest_data(data)
        component = manifest.components[0].model_copy(update={"licence_url": url})
        with pytest.raises(ComponentsInventoryError):
            build_components_inventory(manifest.model_copy(update={"components": (component, *manifest.components[1:])}))


def test_inventory_problems_detects_a_hand_edited_inventory() -> None:
    fresh = render_components_inventory()
    assert not inventory_problems(fresh)

    edited = fresh.replace("BUSL-1.1", "EDITED", 1)
    problems = inventory_problems(edited)

    assert problems
    assert "diverges from the version manifest" in problems[0]

    trailing_newline_problems = inventory_problems(fresh.rstrip("\n"))

    assert trailing_newline_problems
    assert "trailing line endings" in trailing_newline_problems[0]


def test_generator_main_checks_committed_inventory_and_reports_drift(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    inventory_file = tmp_path / "components_inventory.json"
    write_components_inventory(inventory_file)

    assert GENERATOR.main(["--inventory", str(inventory_file)]) == 0
    assert inventory_file.read_text(encoding="utf-8") == render_components_inventory()

    inventory_file.write_text(render_components_inventory().replace("BUSL-1.1", "EDITED", 1), encoding="utf-8")
    assert GENERATOR.main(["--inventory", str(inventory_file)]) == 1
    assert "diverges from the version manifest" in capsys.readouterr().err

    inventory_file.unlink()
    assert GENERATOR.main(["--inventory", str(inventory_file)]) == 1
    assert "cannot read components inventory" in capsys.readouterr().err

    bad_manifest = tmp_path / "manifest.yaml"
    bad_manifest.write_text("schema_version: [", encoding="utf-8")
    assert GENERATOR.main(["--manifest", str(bad_manifest), "--inventory", str(inventory_file)]) == 1
    assert "version manifest is invalid" in capsys.readouterr().err


def test_generator_main_writes_the_inventory_from_the_manifest(tmp_path: Path) -> None:
    inventory_file = tmp_path / "written.json"

    assert GENERATOR.main(["--write", "--inventory", str(inventory_file)]) == 0
    assert inventory_file.read_text(encoding="utf-8") == render_components_inventory()
