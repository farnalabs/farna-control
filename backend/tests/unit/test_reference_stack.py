"""Unit tests for installing and listing the pinned reference stack."""

from __future__ import annotations

import copy
import runpy
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

import farna.reference_stack as reference_stack_module
from farna.core.capability_manifest import CapabilityManifest, contract_reference_manifest
from farna.port_contracts import Port, registered_ports
from farna.reference_stack import (
    ReferenceStackError,
    install_reference_stack,
    render_reference_stack_listing,
)
from farna.version_manifest import VersionManifest, VersionManifestError, validate_manifest_data

REPO_ROOT = next(parent for parent in Path(__file__).resolve().parents if (parent / "scripts" / "generate_version_manifest_tables.py").exists())
MANIFEST_PATH = REPO_ROOT / "backend" / "src" / "farna" / "version_manifest" / "manifest.yaml"


def _manifest_data() -> dict[str, Any]:
    data = yaml.safe_load(MANIFEST_PATH.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return copy.deepcopy(data)


def test_install_reference_stack_binds_every_closed_port() -> None:
    installation = install_reference_stack()

    assert installation.id == "beta-reference-stack"
    assert installation.version == "1.0.0"
    assert installation.stack_tuple == "python-uv-pytest"
    assert [binding.port for binding in installation.bindings] == [port.value for port in registered_ports()]
    for binding in installation.bindings:
        assert binding.adapter == f"contract-reference:{binding.port}"
        assert binding.adapter_version == "1.0"
        assert binding.contract_version == "1.0"
        assert binding.manifest_digest.startswith("sha256:")
        assert binding.claimable_as_supported is True
        assert binding.proof_references
        assert all(label.endswith(":passed") for label in binding.proof_references)


def test_render_reference_stack_listing_names_each_bound_port() -> None:
    listing = render_reference_stack_listing(install_reference_stack())

    lines = listing.splitlines()
    assert lines[0] == "Beta reference stack (beta-reference-stack) version 1.0.0; stack tuple python-uv-pytest"
    for port in Port:
        assert any(line.startswith(f"{port.value} -> contract-reference:{port.value} ") for line in lines[1:])


def test_install_reference_stack_rejects_a_binding_that_differs_from_its_adapter_manifest() -> None:
    data = _manifest_data()
    data["reference_stack"]["bindings"][0]["adapter"] = "contract-reference:renamed"
    manifest = validate_manifest_data(data)

    with pytest.raises(ReferenceStackError, match="declares adapter 'contract-reference:renamed' but its adapter manifest"):
        install_reference_stack(manifest)


def test_install_reference_stack_rejects_an_adapter_manifest_without_a_passing_conformance_proof(monkeypatch: pytest.MonkeyPatch) -> None:
    def _unproven(port: Port) -> CapabilityManifest:
        return contract_reference_manifest(port).model_copy(update={"proof_references": ()})

    monkeypatch.setattr(reference_stack_module, "contract_reference_manifest", _unproven)

    with pytest.raises(ReferenceStackError, match="has no current passing conformance kit proof"):
        install_reference_stack()


def test_reference_stack_cli_main_lists_every_bound_port(capsys: pytest.CaptureFixture[str]) -> None:
    exit_code = reference_stack_module.main([])

    captured = capsys.readouterr()
    assert exit_code == 0
    for port in registered_ports():
        assert f"{port.value} -> contract-reference:{port.value}" in captured.out


def test_reference_stack_cli_main_reports_an_invalid_manifest(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    def _fail() -> VersionManifest:
        raise VersionManifestError("manifest is invalid for the smoke case")

    monkeypatch.setattr(reference_stack_module, "install_reference_stack", _fail)

    exit_code = reference_stack_module.main([])

    captured = capsys.readouterr()
    assert exit_code == 1
    assert "FAILED: manifest is invalid for the smoke case" in captured.err


def test_install_reference_stack_rejects_an_unknown_port_on_a_constructed_manifest() -> None:
    data = _manifest_data()
    data["reference_stack"]["bindings"][0]["port"] = "mystery_port"
    manifest = VersionManifest.model_validate(data)

    with pytest.raises(ReferenceStackError, match="binds unknown port 'mystery_port'"):
        install_reference_stack(manifest)


def test_install_reference_stack_rejects_a_manifest_missing_a_closed_port() -> None:
    data = _manifest_data()
    data["reference_stack"]["bindings"] = data["reference_stack"]["bindings"][1:]
    manifest = VersionManifest.model_validate(data)

    with pytest.raises(ReferenceStackError, match="missing closed port binding"):
        install_reference_stack(manifest)


def test_proof_reference_labels_record_not_passed_proofs() -> None:
    manifest = contract_reference_manifest(Port.TRACKER)
    proof = manifest.proof_references[0]
    unproven = manifest.model_copy(update={"proof_references": (proof.model_copy(update={"passed": False}),)})

    labels = reference_stack_module._proof_reference_labels(unproven)

    assert labels[0].endswith(":not_passed")


def test_install_reference_stack_rejects_a_duplicate_port_on_a_constructed_manifest() -> None:
    data = _manifest_data()
    data["reference_stack"]["bindings"].append(copy.deepcopy(data["reference_stack"]["bindings"][0]))
    manifest = VersionManifest.model_validate(data)

    with pytest.raises(ReferenceStackError, match="binds port 'agent_runtime' more than once"):
        install_reference_stack(manifest)


def test_module_entrypoint_runs_main_when_executed_as_a_script(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(sys, "argv", ["farna.reference_stack"])

    with pytest.raises(SystemExit) as exc_info:
        runpy.run_path(str(reference_stack_module.__file__), run_name="__main__")

    assert exc_info.value.code == 0
    assert "agent_runtime -> contract-reference:agent_runtime" in capsys.readouterr().out
