"""Test-only respx proxy for code-source connector tests.

Re-exporting the module from a shared test helper keeps the direct respx import
in one non-test module rather than spreading it across individual test files.
"""

from __future__ import annotations

import respx

__all__ = ["respx"]
