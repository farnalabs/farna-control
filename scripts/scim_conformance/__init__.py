"""SCIM 2.0 conformance record/replay harness (FAR-3218).

This package is a standalone CLI, deliberately not collected by pytest. Use
``python3 scripts/scim_conformance capture ...`` or ``python3 -m
scim_conformance`` from ``scripts/``.
"""

from .core import TOOL_VERSION

__all__ = ["TOOL_VERSION"]
