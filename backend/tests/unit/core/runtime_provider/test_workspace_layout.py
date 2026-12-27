from __future__ import annotations

import pytest

from farna.core.runtime_provider.workspace_layout import (
    BRIDGE_CMD_FILENAME,
    BRIDGE_CONFIG_FILENAME,
    BRIDGE_SCRIPT_FILENAME,
    CONTROL_HOME,
    MANAGED_INPUT_DEST_DENYLIST,
    InvalidManagedInputDestError,
    canonicalise_managed_input_dest,
    is_managed_input_root,
    is_reserved_control_path,
)
from farna.core.runtime_provider.workspace_path_mapping import select_logical_root

_RESERVED_DESTS = (
    "prompt.md",
    "/home/user/prompt.md",
    "/home/user/repo/prompt.md",
    "input.json",
    "output.json",
    "agent.log",
    "agent_command.sh",
    "schemas",
    "/home/user/schemas/node-1/input.active.json",
    ".farna",
    "/home/user/.farna/agent-bundle.json",
    BRIDGE_SCRIPT_FILENAME,
    BRIDGE_CONFIG_FILENAME,
    BRIDGE_CMD_FILENAME,
    "agent-bundle.json",
    "bootstrap-error.json",
    "harness-command.sh",
    "runner-manifest.json",
)


@pytest.mark.parametrize("dest", _RESERVED_DESTS, ids=lambda dest: dest.replace("/", "_"))
def test_canonicalise_managed_input_dest_rejects_reserved_control_names(dest: str) -> None:
    with pytest.raises(InvalidManagedInputDestError, match="denied path component"):
        canonicalise_managed_input_dest(dest)


def test_reserved_control_names_cover_control_artefacts() -> None:
    expected = {
        ".farna",
        ".git",
        ".gitconfig",
        ".git-policy",
        BRIDGE_CMD_FILENAME,
        ".ssh",
        "agent-bundle.json",
        "agent.log",
        "agent_command.sh",
        "bootstrap-error.json",
        "harness-command.sh",
        "input.json",
        BRIDGE_SCRIPT_FILENAME,
        BRIDGE_CONFIG_FILENAME,
        "output.json",
        "prompt.md",
        "runner-manifest.json",
        "schemas",
    }
    assert expected <= MANAGED_INPUT_DEST_DENYLIST


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("/home/user/prompt.md", True),
        ("/home/user/repo/../schemas/x", True),
        ("/home/user/.farna/agent-bundle.json", True),
        (r"/home/user\prompt.md", True),
        ("/home/user/repo/file.txt", False),
        ("/home/user", False),
        ("/workspace/repo", False),
        ("relative/path", False),
    ],
    ids=["prompt", "dotdot_schema", "farna", "backslash", "repo", "home_root", "workspace", "relative"],
)
def test_is_reserved_control_path(path: str, expected: bool) -> None:
    assert is_reserved_control_path(path) is expected


@pytest.mark.parametrize(
    ("root", "expected"),
    [
        ("/home/user/repo", True),
        ("/home/user/nested/repo", True),
        ("/home/user/prompt.md", False),
        ("/home/user/schemas/x", False),
        ("/home/user", False),
        ("/workspace/repo", False),
        ("/tmp/repo", False),
    ],
    ids=["repo", "nested", "prompt", "schemas", "home_root", "workspace", "tmp"],
)
def test_is_managed_input_root(root: str, expected: bool) -> None:
    assert is_managed_input_root(root) is expected


def test_select_logical_root_prefers_control_root_for_reserved_paths() -> None:
    roots = (
        ("/home/user/schemas/deep", "/workspace/schemas/deep"),
        (CONTROL_HOME, "/control"),
        ("/home/user/repo", "/workspace/repo"),
    )
    assert select_logical_root("/home/user/schemas/deep/x", roots) == (CONTROL_HOME, "/control")
    assert select_logical_root("/home/user/repo/file.txt", roots) == ("/home/user/repo", "/workspace/repo")


def test_select_logical_root_without_control_root_does_not_prefer_reserved_path() -> None:
    roots = (("/home/user/repo", "/workspace/repo"),)
    assert select_logical_root("/home/user/prompt.md", roots) is None
    assert select_logical_root("/home/user/repo/file.txt", roots) == ("/home/user/repo", "/workspace/repo")
