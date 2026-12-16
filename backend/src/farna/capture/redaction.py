"""Redaction-before-write boundary for observation capture (OBS-02 / OBS-03).

Every capture payload is scrubbed for credentials before validation and before
the row is staged. A scrub failure yields a deterministic tombstone payload and
the caller marks the row capture-degraded; the scrubbed value never appears in
the tombstone.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, cast

from farna.credential_redaction import REDACTED_VALUE, scrub_credentials

CAPTURE_TOMBSTONE_REASON = "scrub_failed"


class CaptureScrubError(RuntimeError):
    """Raised when a capture payload cannot be scrubbed."""


def scrub_capture_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Return a deep-copied payload with credentials redacted before persistence."""
    if not isinstance(payload, Mapping):
        return cast(dict[str, Any], payload)
    scrubbed, _changed = scrub_credentials(
        dict(payload),
        sentinel=REDACTED_VALUE,
        scrub_keys=True,
    )
    return cast(dict[str, Any], scrubbed)


def capture_tombstone_payload() -> dict[str, Any]:
    """Return the tombstone payload written when scrubbing fails."""
    return {
        "tombstone": True,
        "capture_degraded": True,
        "reason": CAPTURE_TOMBSTONE_REASON,
    }


__all__ = [
    "CAPTURE_TOMBSTONE_REASON",
    "CaptureScrubError",
    "capture_tombstone_payload",
    "scrub_capture_payload",
]
