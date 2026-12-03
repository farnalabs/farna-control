"""Typed failures for the licence gate node (FAR-2935).

The node fails CLOSED: a configuration problem or an unresolvable install
scope raises rather than silently skipping the scan, and a blocking verdict
raises after the verdict has been committed. Both are ``RuntimeError``
subclasses so the pipeline executor terminalises the run as failed with the
message intact.
"""

from __future__ import annotations

from typing import Any


class LicenceGateError(RuntimeError):
    """Base class for a licence-gate node failure."""


class LicenceGateConfigurationError(LicenceGateError):
    """The node or run is misconfigured; the gate cannot evaluate and fails closed."""


class LicenceGateBlockedError(LicenceGateError):
    """The deterministic verdict blocked the run.

    The verdict was committed BEFORE this is raised, so the recorded verdict is
    the blocking one even though the run/node fails.
    """

    def __init__(self, verdict: dict[str, Any]) -> None:
        blocking = verdict.get("blocking") or []
        details = ", ".join(f"{item.get('package', '?')} ({item.get('licence', 'unknown')}, {item.get('severity', 'unknown')})" for item in blocking[:5] if isinstance(item, dict))
        suffix = f": {details}" if details else ""
        super().__init__(f"licence gate blocked the run{suffix}")
        self.verdict = verdict
