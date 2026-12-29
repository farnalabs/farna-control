"""Canonical JSON serialisation shared by the evidence pack and snapshot identity.

The signed evidence manifest and the binding snapshot identity digest must be
produced by the same canonical byte contract (compact JSON, sorted keys,
literal UTF-8, UTF-8 encoding). It lives in a neutral leaf module so both the
evidence-pack package and the binding-snapshot identity helpers can import it
without a package cycle.

The UTF-16 key-ordered form matches the ``farna-bootstrapper`` canonical JSON
writer, whose object key order distinguishes non-BMP characters from the
code-point order used by ``canonical_json_bytes`` above.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

__all__ = ["CanonicalJSONError", "canonical_json_bytes", "canonical_json_utf16", "canonical_json_utf16_file", "utf16_key"]


class CanonicalJSONError(ValueError):
    """Raised when a value cannot be represented in canonical JSON."""


def utf16_key(value: str) -> bytes:
    """Return the UTF-16 big-endian sort key used for canonical JSON object keys."""
    return value.encode("utf-16-be")


def _sort_utf16(value: Any) -> Any:
    if isinstance(value, Mapping):
        for key in value:
            if not isinstance(key, str):
                raise CanonicalJSONError("canonical JSON object keys must be strings")
        return {key: _sort_utf16(value[key]) for key in sorted(value, key=utf16_key)}
    if isinstance(value, (list, tuple)):
        return [_sort_utf16(item) for item in value]
    if value is None or isinstance(value, (str, int, bool)):
        return value
    raise CanonicalJSONError("canonical JSON values must be JSON primitives")


def canonical_json_utf16(value: Any) -> str:
    """Return compact canonical JSON with object keys ordered by UTF-16 code units."""
    return json.dumps(_sort_utf16(value), ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def canonical_json_utf16_file(value: Any) -> str:
    """Return canonical JSON with UTF-16-ordered keys, two-space indent and one trailing newline."""
    return f"{json.dumps(_sort_utf16(value), ensure_ascii=False, indent=2, allow_nan=False)}\n"


def canonical_json_bytes(payload: Mapping[str, Any]) -> bytes:
    """Serialise *payload* to the canonical bytes covered by the signature."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
