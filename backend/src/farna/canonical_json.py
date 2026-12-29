"""Canonical JSON serialisation shared by the evidence pack, snapshot identity and agent bundles.

The signed evidence manifest and the binding snapshot identity digest must be
produced by the same canonical byte contract (compact JSON, sorted keys,
literal UTF-8, UTF-8 encoding). The agent bundle resolved digest orders object
keys by UTF-16 code unit to match farna-bootstrapper's output. These helpers
live in a neutral leaf module so the evidence-pack, snapshot and agent-bundle
packages can share one implementation without a package cycle.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from typing import Any

__all__ = ["canonical_json", "canonical_json_bytes", "sha256_hex", "sort_value", "utf16_key"]


def canonical_json_bytes(payload: Mapping[str, Any]) -> bytes:
    """Serialise *payload* to the canonical bytes covered by the signature."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def utf16_key(value: str) -> bytes:
    """Return the UTF-16 code-unit sort key matching farna-bootstrapper key ordering."""
    return value.encode("utf-16-be")


def sort_value(value: Any) -> Any:
    """Return *value* with object keys in UTF-16 code-unit order and sequences as lists."""
    if isinstance(value, Mapping):
        for key in value:
            if not isinstance(key, str):
                raise TypeError("canonical JSON object keys must be strings")
        return {key: sort_value(value[key]) for key in sorted(value, key=utf16_key)}
    if isinstance(value, (list, tuple)):
        return [sort_value(item) for item in value]
    if value is None or isinstance(value, (str, int, bool)):
        return value
    raise TypeError("canonical JSON values must be JSON primitives")


def canonical_json(value: Any) -> str:
    """Return compact canonical JSON matching farna-bootstrapper key ordering and escaping."""
    return json.dumps(sort_value(value), ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def sha256_hex(value: str | bytes) -> str:
    """Return the lower-case SHA-256 hex digest of UTF-8 text or raw bytes."""
    data = value.encode("utf-8") if isinstance(value, str) else value
    return hashlib.sha256(data).hexdigest()
