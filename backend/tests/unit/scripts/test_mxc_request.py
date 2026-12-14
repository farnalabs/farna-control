"""Contract tests for the ONE shared MXC request builder (scripts/mxc_request.py).

The build smoke tests and the product adapter (FAR-3279) must author the same
MXC 1.0.0 one-shot request and invoke the executor with the same CLI shape
(``--config <path> --log-file <path>``). These tests assert:

* the builder emits the exact adapter request shape for every containment in
  the pin (version 1.0.0, containerId, containment, process commandLine/cwd/
  timeout/env/inheritDefaultEnv, filesystem paths, fallback, and the
  containment-specific network control);
* the child environment is the scrub allowlist (secrets never cross in);
* the CLI builds a request from the real pin and refuses invalid input;
* when the product adapter module is present in the checkout, the builder's
  output is EQUAL to the adapter's ``build_sandbox_request`` for every pin
  platform; and the pin's containment types match the adapter's contract;
* the workflow uses the shared builder and the adapter CLI shape and carries
  none of the old hardcoded contract literals.
"""

from __future__ import annotations

import importlib
import json
import subprocess
import sys
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path
from typing import Any

import pytest


def _repo_root() -> Path:
    for parent in Path(__file__).resolve().parents:
        if (parent / "scripts" / "mxc_request.py").is_file():
            return parent
    raise RuntimeError("Could not find repo root (scripts/mxc_request.py)")


REPO_ROOT = _repo_root()
SCRIPTS_DIR = REPO_ROOT / "scripts"
SHIPPED_PIN_PATH = REPO_ROOT / "deploy" / "mxc" / "PIN.json"
SHIPPED_PIN: dict[str, Any] = json.loads(SHIPPED_PIN_PATH.read_text(encoding="utf-8"))
_MXC_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "mxc-build.yml"


def _load_script(name: str) -> Any:
    loader = SourceFileLoader(name, str(SCRIPTS_DIR / f"{name}.py"))
    module = module_from_spec(spec_from_loader(name, loader))
    sys.modules[name] = module
    loader.exec_module(module)
    return module


mxc_gates = _load_script("mxc_gates")
mxc_request = _load_script("mxc_request")


def _env_keys(request: dict[str, Any]) -> set[str]:
    entries = request["process"]["env"]
    return {entry.split("=", 1)[0] for entry in entries}


def test_request_shape_matches_the_adapter_contract_for_every_pin_platform(tmp_path: Path) -> None:
    ws = str(tmp_path / "ws")
    ro = str(tmp_path / "ro")
    resolved_ws = str(Path(ws).resolve())
    resolved_ro = str(Path(ro).resolve())

    for platform in SHIPPED_PIN["platforms"]:
        request = mxc_request.build_for_platform(
            SHIPPED_PIN,
            platform["id"],
            workspace_dir=ws,
            command_line="./probe.sh",
            container_id="cid-" + platform["id"],
            readonly_paths=(ro,),
        )
        assert request["version"] == "1.0.0"
        assert request["containerId"] == "cid-" + platform["id"]
        assert request["containment"] == platform["containment"]
        assert request["process"]["commandLine"] == "./probe.sh"
        assert request["process"]["cwd"] == resolved_ws
        assert request["process"]["timeout"] == 300000
        assert request["process"]["inheritDefaultEnv"] is False
        assert request["filesystem"]["readwritePaths"] == [resolved_ws]
        assert request["filesystem"]["readonlyPaths"] == [resolved_ro]
        assert request["fallback"] == {"allowDaclMutation": True}
        for entry in request["process"]["env"]:
            assert "=" in entry
        if platform["containment"] == "processcontainer":
            assert not request["processContainer"]["capabilities"]
            assert "network" not in request
        else:
            assert request["network"]["egress"]["default"] == "deny"
            assert request["network"]["ingress"]["default"] == "deny"
            assert request["network"]["ingress"]["hostLoopback"] == "deny"
            assert "processContainer" not in request


def test_allow_network_adds_the_containment_specific_allowance(tmp_path: Path) -> None:
    windows = mxc_request.build_request(
        containment="processcontainer",
        workspace_dir=str(tmp_path),
        command="cmd.exe /c echo hi",
        container_id="cid-win",
        allow_network=True,
    )
    assert windows["processContainer"]["capabilities"] == ["internetClient"]

    linux = mxc_request.build_request(
        containment="bubblewrap",
        workspace_dir=str(tmp_path),
        command="./probe.sh",
        container_id="cid-linux",
        allow_network=True,
    )
    assert linux["network"]["egress"]["default"] == "allow"
    assert linux["network"]["ingress"]["default"] == "deny"


def test_child_environment_is_the_scrub_allowlist(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FERNET_KEY", "SEEDED_ZZZ")
    monkeypatch.setenv("DATABASE_URL", "postgres://SEEDED_DB_ZZZ")
    monkeypatch.setenv("FARNA_CONTROL_OPENCODE_API_KEY", "SEEDED_API_ZZZ")
    request = mxc_request.build_request(
        containment="bubblewrap",
        workspace_dir=str(tmp_path),
        command=["./probe.sh"],
        container_id="cid",
    )
    keys = _env_keys(request)
    assert "FERNET_KEY" not in keys
    assert "DATABASE_URL" not in keys
    assert "FARNA_CONTROL_OPENCODE_API_KEY" not in keys
    assert keys <= set(mxc_request.CHILD_ENV_ALLOWLIST)


def test_explicit_extra_env_is_added(tmp_path: Path) -> None:
    request = mxc_request.build_request(
        containment="seatbelt",
        workspace_dir=str(tmp_path),
        command="./probe.sh",
        container_id="cid",
        extra_env=(("OPENCODE_API_KEY", "abc"),),
    )
    assert "OPENCODE_API_KEY" in _env_keys(request)
    assert "OPENCODE_API_KEY=abc" in request["process"]["env"]


def test_command_tokens_are_joined_with_the_adapter_quoting(tmp_path: Path) -> None:
    assert mxc_request.join_command(["echo", "a b", 'say "hi"']) == 'echo "a b" "say \\"hi\\""'
    request = mxc_request.build_request(
        containment="bubblewrap",
        workspace_dir=str(tmp_path),
        command=["echo", "a b"],
        container_id="cid",
    )
    assert request["process"]["commandLine"] == 'echo "a b"'


def test_an_empty_command_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="non-empty command"):
        mxc_request.build_request(containment="bubblewrap", workspace_dir=str(tmp_path), command=[], container_id="cid")
    with pytest.raises(ValueError, match="non-empty command"):
        mxc_request.build_request(containment="bubblewrap", workspace_dir=str(tmp_path), command="   ", container_id="cid")


def test_an_unknown_containment_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="unsupported containment"):
        mxc_request.build_request(containment="docker", workspace_dir=str(tmp_path), command="./probe.sh", container_id="cid")


def test_extra_temp_dir_is_added_to_readwrite_paths(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    temp = tmp_path / "tmp"
    request = mxc_request.build_request(
        containment="bubblewrap",
        workspace_dir=str(workspace),
        temp_dir=str(temp),
        command="./probe.sh",
        container_id="cid",
    )
    assert request["filesystem"]["readwritePaths"] == [str(workspace.resolve()), str(temp.resolve())]


def test_cli_builds_a_request_from_the_real_pin(tmp_path: Path) -> None:
    platform = SHIPPED_PIN["platforms"][0]
    out = tmp_path / "request.json"
    result = subprocess.run(  # noqa: S603 - fixed argv: this interpreter and a repository-owned script
        [
            sys.executable,
            str(SCRIPTS_DIR / "mxc_request.py"),
            "build",
            "--pin",
            str(SHIPPED_PIN_PATH),
            "--platform",
            platform["id"],
            "--workspace",
            str(tmp_path / "ws"),
            "--command-line",
            "cmd.exe /c MXC_SMOKE_OK.cmd",
            "--container-id",
            "smoke-1",
            "--out",
            str(out),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    request = json.loads(out.read_text(encoding="utf-8"))
    assert request["version"] == "1.0.0"
    assert request["containment"] == platform["containment"]
    assert request["containerId"] == "smoke-1"
    assert request["process"]["commandLine"] == "cmd.exe /c MXC_SMOKE_OK.cmd"
    assert "built" in result.stdout


def test_cli_rejects_an_unknown_platform_as_cannot_run(tmp_path: Path) -> None:
    result = subprocess.run(  # noqa: S603 - fixed argv: this interpreter and a repository-owned script
        [
            sys.executable,
            str(SCRIPTS_DIR / "mxc_request.py"),
            "build",
            "--pin",
            str(SHIPPED_PIN_PATH),
            "--platform",
            "not-a-platform",
            "--workspace",
            str(tmp_path / "ws"),
            "--command-line",
            "./probe.sh",
            "--container-id",
            "smoke-1",
            "--out",
            str(tmp_path / "request.json"),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert result.returncode == 2
    assert "unknown platform" in result.stderr


def test_cli_refuses_an_empty_command_line(tmp_path: Path) -> None:
    result = subprocess.run(  # noqa: S603 - fixed argv: this interpreter and a repository-owned script
        [
            sys.executable,
            str(SCRIPTS_DIR / "mxc_request.py"),
            "build",
            "--pin",
            str(SHIPPED_PIN_PATH),
            "--platform",
            SHIPPED_PIN["platforms"][0]["id"],
            "--workspace",
            str(tmp_path / "ws"),
            "--command-line",
            "   ",
            "--container-id",
            "smoke-1",
            "--out",
            str(tmp_path / "request.json"),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert result.returncode == 1
    assert "non-empty command" in result.stderr
    assert not (tmp_path / "request.json").exists()


# ---------------------------------------------------------------------------
# contract against the product adapter (FAR-3279)
# ---------------------------------------------------------------------------

#: The containment the FAR-3279 adapter authors, per pin platform.
_ADAPTER_CONTAINMENT_BY_PLATFORM = {
    "windows-x64": "processcontainer",
    "linux-x64": "bubblewrap",
    "linux-arm64": "bubblewrap",
    "macos-arm64": "seatbelt",
    "macos-x64": "seatbelt",
}

#: The sys.platform value the adapter's own containment map keys on.
_ADAPTER_SYS_PLATFORM = {
    "windows-x64": "win32",
    "linux-x64": "linux",
    "linux-arm64": "linux",
    "macos-arm64": "darwin",
    "macos-x64": "darwin",
}


def _load_adapter() -> Any | None:
    """Import the FAR-3279 adapter when it is present in this checkout."""
    try:
        return importlib.import_module("farna.core.runtime_provider.process_sandbox")
    except ImportError:
        return None


def test_pin_containments_match_the_adapter_contract() -> None:
    assert mxc_request.MXC_SCHEMA_VERSION == "1.0.0"
    assert mxc_request.SUPPORTED_CONTAINMENTS == ("processcontainer", "bubblewrap", "seatbelt")
    by_id = {platform["id"]: platform for platform in SHIPPED_PIN["platforms"]}
    assert set(by_id) == set(_ADAPTER_CONTAINMENT_BY_PLATFORM)
    for platform_id, containment in _ADAPTER_CONTAINMENT_BY_PLATFORM.items():
        assert by_id[platform_id]["containment"] == containment


def test_shared_builder_equals_the_adapter_request_when_the_adapter_is_present(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = _load_adapter()
    if adapter is None:
        # FAR-3279 lands the adapter on a separate branch. This branch still
        # pins the adapter's contract above; once the adapter is in the
        # checkout this test enforces equality field for field.
        return
    ws = str(tmp_path / "ws")
    ro = str(tmp_path / "ro")
    tool = str(tmp_path / "tools")
    for platform in SHIPPED_PIN["platforms"]:
        monkeypatch.setattr(sys, "platform", _ADAPTER_SYS_PLATFORM[platform["id"]])
        command = ["cmd.exe", "/c", "echo hi"]
        policy = adapter.SandboxPolicy(
            workspace_dir=ws,
            temp_dir=tool,
            readonly_paths=(ro,),
            allow_network=False,
            command_timeout_seconds=300,
        )
        adapter_request = adapter.build_sandbox_request(policy, command, container_id="cid-" + platform["id"])
        our_request = mxc_request.build_request(
            containment=platform["containment"],
            workspace_dir=ws,
            temp_dir=tool,
            readonly_paths=(ro,),
            allow_network=False,
            command=command,
            container_id="cid-" + platform["id"],
            timeout_seconds=300,
        )
        assert our_request == adapter_request

        allowed_policy = adapter.SandboxPolicy(workspace_dir=ws, temp_dir=tool, readonly_paths=(ro,), allow_network=True)
        adapter_allowed = adapter.build_sandbox_request(allowed_policy, command, container_id="cid-allow")
        our_allowed = mxc_request.build_request(
            containment=platform["containment"],
            workspace_dir=ws,
            temp_dir=tool,
            readonly_paths=(ro,),
            allow_network=True,
            command=command,
            container_id="cid-allow",
        )
        assert our_allowed == adapter_allowed


def test_the_workflow_uses_the_shared_builder_and_adapter_cli_shape() -> None:
    workflow = _MXC_WORKFLOW.read_text(encoding="utf-8")
    assert "scripts/mxc_request.py build" in workflow
    assert "--config " in workflow
    assert "--log-file " in workflow
    assert "0.9.0-alpha" not in workflow
    assert "backend_unavailable" not in workflow
    assert "MXC_TELEMETRY_PROVIDER_GROUP_GUID" not in workflow
    assert "wxc-exec.exe" not in workflow
    assert "needs.pin.outputs.switch" in workflow
    assert "needs.pin.outputs.switch_must_be" in workflow
    assert "matrix.containment" in workflow


def test_the_workflow_passes_the_pin_derived_outputs_to_stage_and_attest() -> None:
    workflow = _MXC_WORKFLOW.read_text(encoding="utf-8")
    assert "check-toolchain" in workflow
    assert "--source-root mxc-src" in workflow
    assert "--provider-def-root mxc-src/src/target" in workflow
    assert "attest-subjects" in workflow
    assert "actions/attest-build-provenance@" in workflow
    assert "gh attestation verify" in workflow
    assert "verify-artefacts" in workflow


def test_pin_platform_containment_helper_rejects_unknown_values() -> None:
    with pytest.raises(mxc_gates.PinError, match="unsupported containment"):
        mxc_gates.platform_containment({"id": "x", "containment": "docker"})
