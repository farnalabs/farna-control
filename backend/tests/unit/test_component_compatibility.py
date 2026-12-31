"""Unit tests for component compatibility declarations and selection enforcement (COMP-05)."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from farna.component_compatibility import (
    DECLARATION_INCOMPATIBLE_CODE,
    STACK_NOT_DECLARED_CODE,
    STACK_NOT_SUPPORTED_CODE,
    UNKNOWN_COMPONENT_CODE,
    VERSION_NOT_SUPPORTED_CODE,
    ComponentCompatibilityDecision,
    ComponentCompatibilityRefusalError,
    ComponentCompatibilitySelection,
    ComponentCompatibilityUnknownComponentError,
    build_compatibility_report,
    select_component_compatibility,
)
from farna.components_inventory import ComponentCompatibilityRecord, build_components_inventory
from farna.version_manifest import VersionManifestError, load_manifest, validate_manifest_data

REPO_ROOT = next(parent for parent in Path(__file__).resolve().parents if (parent / "scripts" / "generate_version_manifest_tables.py").exists())
MANIFEST_PATH = REPO_ROOT / "backend" / "src" / "farna" / "version_manifest" / "manifest.yaml"


def _manifest_data() -> dict[str, Any]:
    data = yaml.safe_load(MANIFEST_PATH.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return copy.deepcopy(data)


def test_compatible_selection_returns_the_declaration_it_relied_on() -> None:
    inventory = build_components_inventory()

    selection = select_component_compatibility(
        inventory,
        component_id="postgres",
        stack_tuple="typescript-pnpm-vitest",
        version="6.0.2",
    )

    assert selection.component_id == "postgres"
    assert selection.component_name == "PostgreSQL"
    assert selection.stack_tuple == "typescript-pnpm-vitest"
    assert selection.stack_name == "TypeScript with pnpm and vitest"
    assert selection.version == "6.0.2"
    assert selection.compatible is True
    assert selection.reason is None
    assert selection.declared_versions == ("6.0.2",)
    assert selection.reference == "version_manifest.components.postgres.compatibility:typescript-pnpm-vitest"
    assert selection.provenance == "declared"
    assert selection.field_provenance["component_id"] == "declared"
    assert selection.field_provenance["stack_tuple"] == "declared"
    assert selection.field_provenance["version"] == "declared"
    assert selection.field_provenance["compatible"] == "derived"
    assert selection.field_provenance["declared_versions"] == "declared"
    assert selection.field_provenance["reference"] == "derived"


def test_every_compatibility_fact_carries_per_field_provenance() -> None:
    inventory = build_components_inventory()
    for component in inventory.components:
        for record in component.compatibility:
            assert set(record.field_provenance) == {
                "stack_tuple",
                "stack_name",
                "stack_status",
                "stack_versions",
                "status",
                "compatible",
                "versions",
                "reason",
                "reference",
            }
            assert record.provenance == "declared"
            assert record.field_provenance["stack_tuple"] == "declared"
            assert record.field_provenance["versions"] == "declared"
            assert record.field_provenance["compatible"] == "derived"
            assert record.field_provenance["reference"] == "derived"

    report = build_compatibility_report(inventory, stack_tuple="typescript-pnpm-vitest", version="6.0.2")
    for decision in report.components:
        assert set(decision.field_provenance) == {
            "component_id",
            "component_name",
            "compatible",
            "reason",
            "code",
            "declared_versions",
            "reference",
        }
        assert decision.provenance == "declared"
        assert decision.field_provenance["declared_versions"] == "declared"
        assert decision.field_provenance["compatible"] == "derived"
        assert decision.field_provenance["reference"] == "derived"

    selection = select_component_compatibility(inventory, component_id="postgres", stack_tuple="typescript-pnpm-vitest", version="6.0.2")
    assert set(selection.field_provenance) == {
        "component_id",
        "component_name",
        "stack_tuple",
        "stack_name",
        "version",
        "compatible",
        "reason",
        "declared_versions",
        "reference",
    }
    assert selection.field_provenance["compatible"] == "derived"
    assert selection.field_provenance["declared_versions"] == "declared"
    assert selection.field_provenance["reference"] == "derived"


def test_compatibility_models_reject_collapsed_or_incomplete_field_provenance() -> None:
    inventory = build_components_inventory()
    record = next(component for component in inventory.components if component.id == "postgres").compatibility[1]
    record_data = record.model_dump(mode="json")
    record_data["field_provenance"]["compatible"] = "declared"
    with pytest.raises(ValidationError, match="field_provenance"):
        ComponentCompatibilityRecord.model_validate(record_data)

    decision = build_compatibility_report(inventory, stack_tuple="typescript-pnpm-vitest", version="6.0.2").components[0]
    decision_data = decision.model_dump(mode="json")
    decision_data["field_provenance"].pop("component_id")
    with pytest.raises(ValidationError, match="field_provenance"):
        ComponentCompatibilityDecision.model_validate(decision_data)

    selection = select_component_compatibility(inventory, component_id="postgres", stack_tuple="typescript-pnpm-vitest", version="6.0.2")
    selection_data = selection.model_dump(mode="json")
    selection_data["field_provenance"]["reference"] = "declared"
    with pytest.raises(ValidationError, match="field_provenance"):
        ComponentCompatibilitySelection.model_validate(selection_data)


def test_selection_refuses_an_undeclared_stack_with_a_named_reason() -> None:
    inventory = build_components_inventory()

    with pytest.raises(ComponentCompatibilityRefusalError) as exc_info:
        select_component_compatibility(inventory, component_id="postgres", stack_tuple="rust-cargo", version="1.0.0")

    exc = exc_info.value
    assert exc.code == STACK_NOT_DECLARED_CODE
    assert "rust-cargo" in exc.reason
    assert "not declared in the pinned version manifest" in exc.reason


def test_selection_refuses_a_declared_but_unsupported_stack_naming_its_pending_reason() -> None:
    inventory = build_components_inventory()

    with pytest.raises(ComponentCompatibilityRefusalError) as exc_info:
        select_component_compatibility(inventory, component_id="postgres", stack_tuple="python-uv-pytest", version="3.12.4")

    exc = exc_info.value
    assert exc.code == STACK_NOT_SUPPORTED_CODE
    assert "Python with uv and pytest" in exc.reason
    assert "not supported yet" in exc.reason
    assert "passing base end-to-end proof cell" in exc.reason


def test_selection_refuses_an_incompatible_component_declaration_naming_the_declared_reason() -> None:
    inventory = build_components_inventory()

    with pytest.raises(ComponentCompatibilityRefusalError) as exc_info:
        select_component_compatibility(inventory, component_id="queue", stack_tuple="typescript-pnpm-vitest", version="6.0.2")

    exc = exc_info.value
    assert exc.code == DECLARATION_INCOMPATIBLE_CODE
    assert "Queue" in exc.reason
    assert "TypeScript with pnpm and vitest" in exc.reason
    assert "licence policy blocks the Redis 8 queue" in exc.reason


def test_selection_refuses_an_unsupported_version_naming_the_declared_versions() -> None:
    inventory = build_components_inventory()

    with pytest.raises(ComponentCompatibilityRefusalError) as exc_info:
        select_component_compatibility(inventory, component_id="postgres", stack_tuple="typescript-pnpm-vitest", version="9.9.9")

    exc = exc_info.value
    assert exc.code == VERSION_NOT_SUPPORTED_CODE
    assert "PostgreSQL" in exc.reason
    assert "9.9.9" in exc.reason
    assert "6.0.2" in exc.reason


def test_selection_refuses_an_unknown_component() -> None:
    inventory = build_components_inventory()

    with pytest.raises(ComponentCompatibilityUnknownComponentError) as exc_info:
        select_component_compatibility(inventory, component_id="widget", stack_tuple="typescript-pnpm-vitest", version="6.0.2")

    exc = exc_info.value
    assert exc.code == UNKNOWN_COMPONENT_CODE
    assert "Unknown component 'widget'" in exc.reason
    assert "postgres" in exc.reason


def test_selection_refuses_a_component_without_a_compatibility_declaration() -> None:
    inventory = build_components_inventory()
    postgres = next(component for component in inventory.components if component.id == "postgres")
    broken_postgres = postgres.model_copy(update={"compatibility": ()})
    broken = inventory.model_copy(
        update={"components": tuple(broken_postgres if component.id == "postgres" else component for component in inventory.components)},
    )

    with pytest.raises(ComponentCompatibilityRefusalError) as exc_info:
        select_component_compatibility(broken, component_id="postgres", stack_tuple="typescript-pnpm-vitest", version="6.0.2")

    assert exc_info.value.code == DECLARATION_INCOMPATIBLE_CODE
    assert "PostgreSQL does not declare compatibility" in exc_info.value.reason
    assert "TypeScript with pnpm and vitest" in exc_info.value.reason


def test_selection_refuses_an_unsupported_stack_without_a_recorded_pending_reason() -> None:
    inventory = build_components_inventory()
    python_stack = next(stack for stack in inventory.declared_stack_tuples if stack.id == "python-uv-pytest")
    broken_python = python_stack.model_copy(update={"pending_reason": None})
    broken = inventory.model_copy(update={"declared_stack_tuples": (broken_python,)})

    with pytest.raises(ComponentCompatibilityRefusalError) as exc_info:
        select_component_compatibility(broken, component_id="postgres", stack_tuple="python-uv-pytest", version="3.12.4")

    assert exc_info.value.code == STACK_NOT_SUPPORTED_CODE
    assert "no passing end-to-end proof is recorded yet" in exc_info.value.reason


def test_selection_refuses_an_incompatible_declaration_without_a_recorded_reason() -> None:
    inventory = build_components_inventory()
    queue = next(component for component in inventory.components if component.id == "queue")
    declarations = tuple(entry.model_copy(update={"reason": None}) if entry.stack_tuple == "typescript-pnpm-vitest" else entry for entry in queue.compatibility)
    broken_queue = queue.model_copy(update={"compatibility": declarations})
    broken = inventory.model_copy(
        update={"components": tuple(broken_queue if component.id == "queue" else component for component in inventory.components)},
    )

    with pytest.raises(ComponentCompatibilityRefusalError) as exc_info:
        select_component_compatibility(broken, component_id="queue", stack_tuple="typescript-pnpm-vitest", version="6.0.2")

    assert exc_info.value.code == DECLARATION_INCOMPATIBLE_CODE
    assert "no compatibility reason is recorded" in exc_info.value.reason


def test_selection_refuses_a_version_when_no_supported_version_is_declared() -> None:
    inventory = build_components_inventory()
    postgres = next(component for component in inventory.components if component.id == "postgres")
    declaration = postgres.compatibility[1].model_copy(update={"versions": ()})
    broken_postgres = postgres.model_copy(update={"compatibility": (postgres.compatibility[0], declaration)})
    broken = inventory.model_copy(
        update={"components": tuple(broken_postgres if component.id == "postgres" else component for component in inventory.components)},
    )

    with pytest.raises(ComponentCompatibilityRefusalError) as exc_info:
        select_component_compatibility(broken, component_id="postgres", stack_tuple="typescript-pnpm-vitest", version="6.0.2")

    assert exc_info.value.code == VERSION_NOT_SUPPORTED_CODE
    assert "declared compatible version(s): none" in exc_info.value.reason


def test_selection_refuses_a_blank_version() -> None:
    inventory = build_components_inventory()

    with pytest.raises(ComponentCompatibilityRefusalError) as exc_info:
        select_component_compatibility(inventory, component_id="postgres", stack_tuple="typescript-pnpm-vitest", version="   ")

    assert exc_info.value.code == VERSION_NOT_SUPPORTED_CODE
    assert "declared compatible version(s): 6.0.2" in exc_info.value.reason


def test_compatibility_report_reports_selection_allowed_only_when_every_component_is_compatible() -> None:
    inventory = build_components_inventory()
    postgres = next(component for component in inventory.components if component.id == "postgres")
    single = inventory.model_copy(update={"components": (postgres,)})

    allowed = build_compatibility_report(single, stack_tuple="typescript-pnpm-vitest", version="6.0.2")
    refused = build_compatibility_report(single, stack_tuple="typescript-pnpm-vitest", version="9.9.9")
    empty = build_compatibility_report(single.model_copy(update={"components": ()}), stack_tuple="typescript-pnpm-vitest", version="6.0.2")

    assert allowed.selection_allowed is True
    assert allowed.stack_name == "TypeScript with pnpm and vitest"
    assert allowed.stack_status == "supported"
    assert allowed.components[0].compatible is True
    assert allowed.components[0].provenance == "declared"
    assert refused.selection_allowed is False
    assert refused.components[0].code == VERSION_NOT_SUPPORTED_CODE
    assert all(decision.provenance == "declared" for decision in (*allowed.components, *refused.components))
    assert empty.selection_allowed is False
    assert not empty.components


def _compatibility_data(component_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    data = _manifest_data()
    component = next(entry for entry in data["components"] if entry["id"] == component_id)
    return data, component


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        (lambda entry: entry["compatibility"].clear(), "must declare compatibility for every declared stack tuple"),
        (lambda entry: entry["compatibility"].pop(0), "missing compatibility declaration"),
        (lambda entry: entry["compatibility"].append(copy.deepcopy(entry["compatibility"][0])), "more than once"),
        (lambda entry: entry["compatibility"][0].update({"stack_tuple": "rust-cargo"}), "unknown stack tuple"),
        (lambda entry: entry["compatibility"][0].update({"stack_tuple": "   "}), "must record a stack tuple id"),
        (lambda entry: entry["compatibility"][1].update({"versions": []}), "must record at least one exact version"),
        (lambda entry: entry["compatibility"][1].update({"versions": ["latest"]}), "is not an exact numeric version"),
        (lambda entry: entry["compatibility"][1].update({"versions": ["6.0.2", "6.0.2"]}), "repeats a version"),
        (lambda entry: entry["compatibility"][1].update({"reason": "because"}), "must not record a reason"),
    ],
    ids=[
        "empty-compatibility",
        "missing-stack-declaration",
        "duplicate-stack-declaration",
        "unknown-stack",
        "blank-stack",
        "no-versions",
        "non-numeric-version",
        "duplicate-version",
        "compatible-with-reason",
    ],
)
def test_manifest_validation_rejects_invalid_compatible_declarations(mutation: Any, message: str) -> None:
    data, control_plane = _compatibility_data("control_plane")
    mutation(control_plane)

    with pytest.raises(VersionManifestError, match=message):
        validate_manifest_data(data)


def test_manifest_validation_rejects_a_compatible_declaration_on_an_unsupported_stack() -> None:
    data, control_plane = _compatibility_data("control_plane")
    python_declaration = next(entry for entry in control_plane["compatibility"] if entry["stack_tuple"] == "python-uv-pytest")
    python_declaration.update({"status": "compatible", "versions": ["3.12.4"]})
    python_declaration.pop("reason", None)

    with pytest.raises(VersionManifestError, match="must name a supported stack tuple"):
        validate_manifest_data(data)


def test_every_compatible_declaration_names_a_supported_stack() -> None:
    manifest = load_manifest()
    stacks = {stack.id: stack for stack in manifest.supported_stacks}

    for component in (*manifest.components, manifest.farna_router):
        for declaration in component.compatibility:
            if declaration.status == "compatible":
                assert stacks[declaration.stack_tuple].status == "supported"
                assert declaration.versions


def test_manifest_validation_rejects_an_incompatible_declaration_without_a_reason() -> None:
    data, queue = _compatibility_data("queue")
    queue["compatibility"][0]["reason"] = "   "

    with pytest.raises(VersionManifestError, match="must record a reason"):
        validate_manifest_data(data)


def test_manifest_validation_rejects_an_incompatible_declaration_listing_versions() -> None:
    data, queue = _compatibility_data("queue")
    queue["compatibility"][0]["versions"] = ["6.0.2"]

    with pytest.raises(VersionManifestError, match="must not list compatible versions"):
        validate_manifest_data(data)


def test_every_manifest_component_declares_compatibility_for_every_declared_stack() -> None:
    manifest = load_manifest()

    declared = [stack.id for stack in manifest.supported_stacks]
    for component in (*manifest.components, manifest.farna_router):
        assert [declaration.stack_tuple for declaration in component.compatibility] == declared
