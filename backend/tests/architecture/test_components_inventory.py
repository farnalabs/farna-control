"""Architecture guard: the Components inventory (including compatibility) is generated, not hand-edited.

The pinned version manifest is the single source for the Components inventory
artifact ``backend/src/farna/components_inventory.json``. The committed artifact
must equal a fresh render, a hand edit or a manifest change must fail the drift
check, and every declared component and capability delta must appear with every
meaningful field populated.
"""

from __future__ import annotations

import copy
import importlib.util
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from farna.components_inventory import (
    ComponentsInventoryError,
    build_components_inventory,
    inventory_path,
    inventory_problems,
    load_generated_components_inventory,
    render_components_inventory,
)
from farna.version_manifest import load_manifest, validate_manifest_data

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
MANIFEST_PATH = REPO_ROOT / "backend" / "src" / "farna" / "version_manifest" / "manifest.yaml"
GENERATOR_PATH = REPO_ROOT / "scripts" / "generate_components_inventory.py"


def _load_generator():
    spec = importlib.util.spec_from_file_location("generate_components_inventory_architecture_under_test", GENERATOR_PATH)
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


def test_committed_components_inventory_matches_the_version_manifest() -> None:
    manifest = load_manifest()
    committed_text = inventory_path().read_text(encoding="utf-8")

    assert not inventory_problems(committed_text, manifest)
    assert load_generated_components_inventory() == build_components_inventory(manifest)


def test_hand_edited_components_inventory_fails_the_drift_check() -> None:
    manifest = load_manifest()
    committed_text = inventory_path().read_text(encoding="utf-8")
    hand_edited = committed_text.replace("BUSL-1.1", "EDITED", 1)
    assert hand_edited != committed_text

    problems = inventory_problems(hand_edited, manifest)

    assert problems


def test_manifest_component_change_fails_the_generated_inventory_drift_check() -> None:
    data = _manifest_data()
    data["components"][0]["version"] = "9.9.9"
    data["components"][0]["digest"] = "sha256:" + "b" * 64
    changed = validate_manifest_data(data)
    committed_text = inventory_path().read_text(encoding="utf-8")

    problems = inventory_problems(committed_text, changed)

    assert problems
    assert render_components_inventory(changed) != committed_text


def test_manifest_compatibility_change_fails_the_generated_inventory_drift_check() -> None:
    data = _manifest_data()
    data["components"][0]["compatibility"][1]["versions"] = ["6.0.3"]
    data["components"][3]["compatibility"][0]["reason"] = "The seeded reason explains why the queue cannot be used."
    changed = validate_manifest_data(data)
    committed_text = inventory_path().read_text(encoding="utf-8")

    problems = inventory_problems(committed_text, changed)

    assert problems
    assert render_components_inventory(changed) != committed_text


def test_manifest_capability_delta_change_fails_the_generated_inventory_drift_check() -> None:
    data = _manifest_data()
    data["capability_deltas"][0]["effect"] = "The seeded run proceeds without work-item listing."
    changed = validate_manifest_data(data)
    committed_text = inventory_path().read_text(encoding="utf-8")

    problems = inventory_problems(committed_text, changed)

    assert problems


def test_committed_inventory_covers_every_manifest_component_and_delta_with_every_field() -> None:
    manifest = load_manifest()
    inventory = load_generated_components_inventory()

    expected_component_ids = [component.id for component in manifest.components]
    expected_component_ids.append(manifest.farna_router.id)
    assert [component.id for component in inventory.components] == expected_component_ids

    for component in inventory.components:
        assert component.name.strip()
        assert component.licence.strip()
        assert component.licence_links
        for link in component.licence_links:
            assert link.licence.strip()
            assert link.url.startswith("https://")
        assert component.curatorial_health.state in {"complete", "needs_attention", "pending"}
        assert component.digest_pinned is (component.digest is not None)
        assert [entry.stack_tuple for entry in component.compatibility] == [stack.id for stack in manifest.supported_stacks]
        for entry in component.compatibility:
            assert entry.stack_name.strip()
            assert entry.stack_versions
            assert entry.reference.strip()
            assert entry.provenance == "declared"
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

    assert len(inventory.capability_deltas) == len(manifest.capability_deltas)
    for delta, declared in zip(inventory.capability_deltas, manifest.capability_deltas, strict=True):
        assert delta.port == declared.port
        assert delta.adapter_identifier == declared.adapter
        assert delta.capability == declared.capability
        assert delta.requirement == declared.requirement
        assert delta.reason == declared.reason
        assert delta.effect == declared.effect
        assert delta.source_identity == f"{declared.adapter} {str(declared.port).replace('_', ' ')}"
        assert delta.contract_version.strip()
        assert delta.adapter_version.strip()
        assert delta.reference.strip()


def test_generated_inventory_artifact_is_present_and_drift_check_is_green_on_the_tree() -> None:
    assert inventory_path().is_file()
    assert GENERATOR.main([]) == 0


def test_loading_a_missing_inventory_artifact_fails_loudly(tmp_path: Path) -> None:
    with pytest.raises(ComponentsInventoryError, match="cannot read components inventory"):
        load_generated_components_inventory(tmp_path / "absent.json")
