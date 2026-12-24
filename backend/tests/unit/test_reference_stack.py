"""Unit tests for installing and listing the pinned reference stack."""

from __future__ import annotations

import copy
import runpy
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import yaml

import farna.reference_stack as reference_stack_module
from farna.core.capability_manifest import CapabilityManifestError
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
        assert binding.conformance_proof.startswith("conformance_kit:1.0:sha256:")
        assert binding.conformance_proof.endswith(":passed")


def test_render_reference_stack_listing_names_each_bound_port() -> None:
    installation = install_reference_stack()
    listing = render_reference_stack_listing(installation)

    lines = listing.splitlines()
    assert lines[0] == "Beta reference stack (beta-reference-stack) version 1.0.0; stack tuple python-uv-pytest"
    assert [line.split(" -> ", maxsplit=1)[0] for line in lines[1:]] == [port.value for port in Port]
    for binding, line in zip(installation.bindings, lines[1:], strict=True):
        assert line == (f"{binding.port} -> {binding.adapter} (adapter {binding.adapter_version}, contract {binding.contract_version}, manifest {binding.manifest_digest}, proof {binding.conformance_proof})")


def test_install_reference_stack_rejects_a_binding_that_differs_from_its_adapter_manifest() -> None:
    data = _manifest_data()
    data["reference_stack"]["bindings"][0]["adapter"] = "contract-reference:renamed"
    manifest = validate_manifest_data(data)

    with pytest.raises(ReferenceStackError, match="declares adapter 'contract-reference:renamed' but its adapter manifest"):
        install_reference_stack(manifest)


def test_install_reference_stack_rejects_a_conformance_kit_result_that_did_not_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    real_run = reference_stack_module.run_conformance_kit

    def _failed(adapter: Any) -> Any:
        return replace(real_run(adapter), passed=False)

    monkeypatch.setattr(reference_stack_module, "run_conformance_kit", _failed)

    with pytest.raises(ReferenceStackError, match="did not pass the conformance kit"):
        install_reference_stack()


@pytest.mark.parametrize(
    ("field", "message"),
    [
        ("adapter_digest", "adapter digest does not match"),
        ("manifest_digest", "manifest digest does not match"),
    ],
)
def test_install_reference_stack_rejects_a_conformance_kit_result_digest_mismatch(monkeypatch: pytest.MonkeyPatch, field: str, message: str) -> None:
    real_run = reference_stack_module.run_conformance_kit

    def _mismatched(adapter: Any) -> Any:
        return replace(real_run(adapter), **{field: "sha256:" + "0" * 64})

    monkeypatch.setattr(reference_stack_module, "run_conformance_kit", _mismatched)

    with pytest.raises(ReferenceStackError, match=message):
        install_reference_stack()


def test_install_reference_stack_wraps_adapter_manifest_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    def _raise(port: Port) -> Any:
        raise CapabilityManifestError(f"bad manifest for {port.value}")

    monkeypatch.setattr(reference_stack_module, "contract_reference_manifest", _raise)

    with pytest.raises(ReferenceStackError, match="adapter manifest failed: bad manifest for agent_runtime"):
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


def test_install_reference_stack_wraps_conformance_kit_manifest_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    def _raise(adapter: Any) -> Any:
        raise CapabilityManifestError("kit input manifest invalid")

    monkeypatch.setattr(reference_stack_module, "run_conformance_kit", _raise)

    with pytest.raises(ReferenceStackError, match="conformance kit could not run: kit input manifest invalid"):
        install_reference_stack()
