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

__all__ = ["CanonicalJsonError", "canonical_json_bytes", "sort_canonical_value", "utf16_canonical_json", "utf16_key"]


class CanonicalJsonError(ValueError):
    """A value the agent bundle canonical form cannot represent."""


def canonical_json_bytes(payload: Mapping[str, Any]) -> bytes:
    """Serialise *payload* to the canonical bytes covered by the signature."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def utf16_key(value: str) -> bytes:
    """Sort key giving UTF-16 code unit order, as used by the agent bundle canonical form."""
    return value.encode("utf-16-be")


def sort_canonical_value(value: Any) -> Any:
    """Return *value* with object keys in UTF-16 order, refusing anything but JSON primitives and containers."""
    if isinstance(value, Mapping):
        for key in value:
            if not isinstance(key, str):
                raise CanonicalJsonError("canonical JSON object keys must be strings")
        return {key: sort_canonical_value(value[key]) for key in sorted(value, key=utf16_key)}
    if isinstance(value, (list, tuple)):
        return [sort_canonical_value(item) for item in value]
    if value is None or isinstance(value, (str, int, bool)):
        return value
    raise CanonicalJsonError("canonical JSON values must be JSON primitives")


def utf16_canonical_json(value: Any) -> str:
    """Compact canonical JSON with UTF-16 key order, the form the published agent version digest covers."""
    return json.dumps(sort_canonical_value(value), ensure_ascii=False, separators=(",", ":"), allow_nan=False)
