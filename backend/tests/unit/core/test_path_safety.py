"""Unit tests for the shared path-component safety check (core/path_safety.py)."""

from __future__ import annotations

import pytest

from farna.core.path_safety import path_component_error


def test_safe_component_returns_none() -> None:
    assert path_component_error("node-123") is None


def test_colon_is_allowed_in_a_non_drive_component() -> None:
    """Real ``attempt_key`` values contain colons; only a drive letter is a path."""
    assert path_component_error("run:abc:node:def:0") is None
    assert path_component_error("1:not-a-drive") is None


@pytest.mark.parametrize(
    ("value", "reason_fragment"),
    [
        ("", "empty"),
        (".", "path traversal"),
        ("..", "path traversal"),
        ("../escape", "path traversal"),
        ("a/b", "path traversal"),
        ("a\\b", "path traversal"),
        ("a\x00b", "NUL"),
        ("C:escape", "absolute path"),
    ],
    ids=[
        "empty",
        "dot",
        "dot-dot",
        "parent-traversal",
        "forward-slash",
        "backslash",
        "nul-byte",
        "drive-letter",
    ],
)
def test_unsafe_component_reports_a_reason(value: str, reason_fragment: str) -> None:
    reason = path_component_error(value)
    assert reason is not None
    assert reason_fragment in reason
