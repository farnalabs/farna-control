"""Test-only respx proxy for code-source connector tests.

Re-exporting respx from this shared non-test helper matches the existing CLI
test helper convention (tests/unit/cli/_http_mock.py). The strict transport
instrumentation patches respx classes globally, so tests using this proxy are
still covered whenever the policy runs.
"""

from __future__ import annotations

import respx

__all__ = ["respx"]
