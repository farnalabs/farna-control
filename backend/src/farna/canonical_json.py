"""Canonical JSON serialisation shared by the evidence pack and snapshot identity.

The signed evidence manifest and the binding snapshot identity digest must be
produced by the same canonical byte contract (compact JSON, sorted keys,
literal UTF-8, UTF-8 encoding). It lives in a neutral leaf module so both the
evidence-pack package and the binding-snapshot identity helpers can import it
without a package cycle.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

__all__ = ["canonical_json_bytes"]


def canonical_json_bytes(payload: Mapping[str, Any]) -> bytes:
    """Serialise *payload* to the canonical bytes covered by the signature."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
