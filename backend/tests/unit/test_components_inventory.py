"""Unit tests for the generated Components inventory (COMP-01, COMP-02, COMP-04)."""

from __future__ import annotations

import copy
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from farna.components_inventory import (
    CURATORIAL_HEALTH_SIGNAL,
    ComponentsInventoryError,
    build_components_inventory,
    inventory_problems,
    load_generated_components_inventory,
    render_components_inventory,
    write_components_inventory,
)
from farna.version_manifest import load_manifest, validate_manifest_data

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

    assert inventory.schema_version == 2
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
