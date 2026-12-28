"""Tests for the shared stdlib-only MXC request and probe contract (FAR-3279/3318).

Covers the per-platform probe argv/parse helpers the product adapter and the CI
build smoke both use, plus the structural re-export that proves the adapter
delegates its pure request/quoting helpers to this one module.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from farna.core.runtime_provider import mxc_request as shared
from farna.core.runtime_provider import process_sandbox as adapter


def test_the_adapter_delegates_its_pure_helpers_to_the_shared_module() -> None:
    assert adapter._join_command is shared.join_command
    assert adapter._join_command_windows is shared.join_command_windows
    assert adapter._join_command_posix is shared.join_command_posix
    assert adapter._quote_windows_arg is shared.quote_windows_arg
    assert adapter._quote_posix_arg is shared.quote_posix_arg
    assert adapter._is_windows_cmd_shell_script is shared.is_windows_cmd_shell_script
    assert adapter.MXC_SCHEMA_VERSION == shared.MXC_SCHEMA_VERSION
    assert adapter._MXC_PROBE_MARKER == shared.EXECUTION_PROBE_MARKER


def test_containment_platform_tables_are_inverse_of_each_other() -> None:
    assert shared.SYS_PLATFORM_BY_CONTAINMENT["processcontainer"] == "win32"
    assert shared.SYS_PLATFORM_BY_CONTAINMENT["bubblewrap"] == "linux"
    assert shared.SYS_PLATFORM_BY_CONTAINMENT["seatbelt"] == "darwin"
    assert shared.CONTAINMENT_BY_PLATFORM["win32"] == "processcontainer"
    assert shared.CONTAINMENT_BY_PLATFORM["linux"] == "bubblewrap"
    assert shared.CONTAINMENT_BY_PLATFORM["darwin"] == "seatbelt"


def test_build_request_uses_a_prebuilt_child_env_when_supplied(tmp_path: Path) -> None:
    request = shared.build_request(
        containment="bubblewrap",
        workspace_dir=str(tmp_path),
        command="./probe.sh",
        container_id="cid",
        child_env=["PATH=/usr/bin", "LANG=C"],
    )
    assert request["process"]["env"] == ["PATH=/usr/bin", "LANG=C"]
    assert request["version"] == "1.0.0"


def test_capability_probe_argv_matches_each_pinned_executor() -> None:
    assert shared.capability_probe_argv("win32") == ["--probe"]
    assert shared.capability_probe_argv("linux") == ["--available-backends"]
    assert not shared.capability_probe_argv("darwin")
    with pytest.raises(ValueError, match="not supported on platform"):
        shared.capability_probe_argv("sunos")


def test_execution_probe_helpers_match_the_pinned_executors() -> None:
    assert shared.requires_execution_probe("win32") is False
    assert shared.requires_execution_probe("linux") is True
    assert shared.requires_execution_probe("darwin") is True
    with pytest.raises(ValueError, match="not supported on platform"):
        shared.requires_execution_probe("sunos")
    assert shared.execution_probe_label("linux") == "linux"
    assert shared.execution_probe_label("darwin") == "macos"
    with pytest.raises(ValueError, match="execution probe is not supported"):
        shared.execution_probe_label("win32")
    command = shared.execution_probe_command()
    assert command[:2] == ["/bin/sh", "-c"]
    assert shared.EXECUTION_PROBE_MARKER in command[2]


def test_parse_windows_probe_accepts_a_json_object_from_bytes_or_text() -> None:
    payload = b'{"tier":"appcontainer","needsDaclAugmentation":false}'
    parsed = shared.parse_windows_probe("wxc-exec.exe", 0, payload, b"")
    assert parsed["tier"] == "appcontainer"
    parsed_text = shared.parse_windows_probe("wxc-exec.exe", 0, payload.decode("utf-8"), "")
    assert parsed_text == parsed


def test_parse_windows_probe_rejects_nonzero_exit_invalid_json_and_non_object() -> None:
    with pytest.raises(shared.ProbeError, match=r"exited 3: probe denied"):
        shared.parse_windows_probe("wxc-exec.exe", 3, b"", b"probe denied")
    with pytest.raises(shared.ProbeError, match=r"exited 4\. The executor is unusable"):
        shared.parse_windows_probe("wxc-exec.exe", 4, b"", b"")
    with pytest.raises(shared.ProbeError, match="did not emit valid JSON"):
        shared.parse_windows_probe("wxc-exec.exe", 0, b"not-json", b"")
    with pytest.raises(shared.ProbeError, match="not a JSON object"):
        shared.parse_windows_probe("wxc-exec.exe", 0, b"[1, 2]", b"")


def test_parse_linux_backends_accepts_a_list_with_bubblewrap() -> None:
    stdout = b'[{"backend":"lxc"},{"backend":" BubbleWrap ","tier":"bwrap-tier","warnings":["warn"]}]'
    backends, bubblewrap = shared.parse_linux_backends("lxc-exec", 0, stdout, b"")
    assert len(backends) == 2
    assert bubblewrap["tier"] == "bwrap-tier"
    backends_text, bubblewrap_text = shared.parse_linux_backends("lxc-exec", 0, stdout.decode("utf-8"), "")
    assert backends_text == backends
    assert bubblewrap_text == bubblewrap


def test_parse_linux_backends_rejects_nonzero_invalid_json_and_non_array() -> None:
    with pytest.raises(shared.ProbeError, match=r"available-backends' exited 2: bad flag"):
        shared.parse_linux_backends("lxc-exec", 2, b"", b"bad flag")
    with pytest.raises(shared.ProbeError, match=r"available-backends' exited 2\. The executor"):
        shared.parse_linux_backends("lxc-exec", 2, b"", b"")
    with pytest.raises(shared.ProbeError, match="did not emit valid JSON"):
        shared.parse_linux_backends("lxc-exec", 0, b"not-json", b"")
    with pytest.raises(shared.ProbeError, match="not a JSON array"):
        shared.parse_linux_backends("lxc-exec", 0, b'{"backend":"bubblewrap"}', b"")


def test_parse_linux_backends_requires_a_usable_bubblewrap_entry() -> None:
    with pytest.raises(shared.ProbeError, match=r"available: \['lxc'\]"):
        shared.parse_linux_backends("lxc-exec", 0, b'[{"backend":"lxc"}, "junk"]', b"")
    with pytest.raises(shared.ProbeError, match="available: none"):
        shared.parse_linux_backends("lxc-exec", 0, b"[]", b"")


def test_validate_execution_probe_accepts_exit_zero_and_marker() -> None:
    assert shared.validate_execution_probe("lxc-exec", "linux", 0, b"MXC_PROBE_OK", b"") is None
    assert shared.validate_execution_probe("mxc-exec-mac", "macos", 0, "MXC_PROBE_OK", "") is None


def test_validate_execution_probe_rejects_failures_and_names_marker_and_detail() -> None:
    with pytest.raises(shared.ProbeError, match=r"execution probe failed \(exit 1, marker present\): bwrap failed"):
        shared.validate_execution_probe("lxc-exec", "linux", 1, b"MXC_PROBE_OK", b"bwrap failed")
    with pytest.raises(shared.ProbeError, match=r"execution probe failed \(exit 0, marker absent\)\. The executor"):
        shared.validate_execution_probe("mxc-exec-mac", "macos", 0, b"nothing", b"")
    with pytest.raises(shared.ProbeError, match=r"execution probe failed \(exit 5, marker absent\): denied"):
        shared.validate_execution_probe("mxc-exec-mac", "macos", 5, b"", b"denied")


def test_windows_and_posix_quoting_helpers_cover_the_edge_tokens() -> None:
    assert shared.quote_windows_arg("") == '""'
    assert shared.quote_windows_arg("plain") == "plain"
    assert shared.quote_windows_arg("hello world") == '"hello world"'
    assert shared.quote_posix_arg("plain/path-1") == "plain/path-1"
    assert shared.quote_posix_arg("a b") == "'a b'"
    assert shared.quote_posix_arg("a'b") == "'a'\\''b'"
    assert shared.join_command(["cmd.exe", "/d", "/s", "/c", 'echo "hi"'], platform="win32") == 'cmd.exe /d /s /c "echo "hi""'
    assert shared.join_command(["/bin/sh", "-c", "printf %s MXC_PROBE_OK"], platform="linux") == "/bin/sh -c 'printf %s MXC_PROBE_OK'"


def test_control_dir_is_appended_to_readwrite_paths(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    control = tmp_path / "control"
    control.mkdir()
    request = shared.build_request(
        containment="bubblewrap",
        workspace_dir=str(workspace),
        control_dir=str(control),
        command="./probe.sh",
        container_id="cid",
    )
    readwrite = request["filesystem"]["readwritePaths"]
    assert readwrite == [str(workspace.resolve()), str(control.resolve())]
    assert request["process"]["cwd"] == str(workspace.resolve())
    without_control = shared.build_request(
        containment="bubblewrap",
        workspace_dir=str(workspace),
        command="./probe.sh",
        container_id="cid",
    )
    assert without_control["filesystem"]["readwritePaths"] == [str(workspace.resolve())]
    same_as_workspace = shared.build_request(
        containment="bubblewrap",
        workspace_dir=str(workspace),
        control_dir=str(workspace),
        command="./probe.sh",
        container_id="cid",
    )
    assert same_as_workspace["filesystem"]["readwritePaths"] == [str(workspace.resolve())]
