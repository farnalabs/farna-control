"""Logical workspace/control path contract shared by host-backed runner providers."""

from __future__ import annotations

CONTROL_HOME = "/home/user"
WORKSPACE_MOUNT = "/workspace"
WORKSPACE_DIR_ENV = "FARNA_CONTROL_WORKSPACE_DIR"

__all__ = ["CONTROL_HOME", "WORKSPACE_DIR_ENV", "WORKSPACE_MOUNT"]
