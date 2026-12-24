"""Treat repository and tracker text as data, never as control input."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Mapping
from typing import Any

DATA_START = "<untrusted-data>"
DATA_END = "</untrusted-data>"
_CREDENTIAL_KEY = r"""["']?(?:[A-Za-z0-9_-]*(?:token|password|secret|api[_-]?key))["']?\s*[:=]\s*"""
_CREDENTIAL_PATTERNS: tuple[tuple[re.Pattern[str], Callable[[re.Match[str]], str]], ...] = (
    (
        re.compile(r"(?i)(authorization\s*[:=]\s*(?:bearer|basic)\s+)[A-Za-z0-9._~+/=-]+"),
        lambda match: f"{match.group(1)}[REDACTED]",
    ),
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]+"), lambda match: f"{match.group(1)}[REDACTED]"),
    (
        re.compile(rf"""(?i)({_CREDENTIAL_KEY})(["'])(?:[^"'\\]|\\.)*\2"""),
        lambda match: f"{match.group(1)}{match.group(2)}[REDACTED]{match.group(2)}",
    ),
    (re.compile(rf"""(?i)({_CREDENTIAL_KEY})[^\s"']+"""), lambda match: f"{match.group(1)}[REDACTED]"),
    (re.compile(r"(https?://)[^\s/@:]+:[^\s/@]+@"), lambda match: f"{match.group(1)}[REDACTED]"),
)
_TOKEN_PREFIXES = re.compile(r"(?<![A-Za-z0-9])(?:gh[pousr]_|github_pat_|sk-|xox[baprs]-)[A-Za-z0-9_-]+")


def _neutralise_markers(value: str) -> str:
    return re.sub(
        r"(?i)<\s*/?\s*untrusted-data\b[^>]*>",
        lambda match: "<\\/untrusted-data>" if re.match(r"(?i)<\s*/", match.group(0)) else "<\\untrusted-data>",
        value,
    )


def data_boundary(value: str, *, label: str = "content") -> str:
    """Delimit untrusted text as inert data under a safe label."""
    safe_label = re.sub(r"[^A-Za-z0-9_.-]", "_", label)
    return f'{DATA_START} label="{safe_label}"\n{_neutralise_markers(value)}\n{DATA_END}'


def redact_secrets(value: str) -> str:
    """Remove token-like credential values from text bound for audit."""
    result = value
    for pattern, replacement in _CREDENTIAL_PATTERNS:
        result = pattern.sub(replacement, result)
    return _TOKEN_PREFIXES.sub("[REDACTED]", result)


def _canonical_value(value: Any) -> Any:
    """Project *value* onto a JSON-safe canonical form, rejecting non-JSON types.

    Sets and frozensets are sorted by the canonical JSON of their elements, so
    the digest is stable across processes and Python hash seeds.
    """
    if value is None or isinstance(value, bool | int | float | str):
        return value
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError(f"hash_input mapping keys must be strings: {type(key).__name__}")
            result[key] = _canonical_value(item)
        return result
    if isinstance(value, set | frozenset):
        items = [_canonical_value(item) for item in value]
        return sorted(items, key=lambda item: json.dumps(item, sort_keys=True, separators=(",", ":"), ensure_ascii=True))
    if isinstance(value, list | tuple):
        return [_canonical_value(item) for item in value]
    raise TypeError(f"hash_input does not accept non-JSON type: {type(value).__name__}")


def hash_input(value: Any) -> str:
    """Hash canonical input for audit without storing its contents."""
    encoded = json.dumps(
        _canonical_value(value),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    ).encode()
    return hashlib.sha256(encoded).hexdigest()
