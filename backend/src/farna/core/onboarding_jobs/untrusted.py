"""Treat repository and tracker text as data, never as control input."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from typing import Any

from farna.core.secret_patterns import SENSITIVE_VALUE_MASK, is_sensitive_key, mask_secret_values_in_text

DATA_START = "<untrusted-data>"
DATA_END = "</untrusted-data>"
_KEY_VALUE_QUOTED = re.compile(r"""(?P<prefix>(?P<key_quote>["']?)(?P<key>[A-Za-z_][A-Za-z0-9_.-]*)(?P=key_quote)\s*[:=]\s*)(?P<quote>["'])(?:[^"'\\]|\\.)*(?P=quote)""")
_KEY_VALUE_UNQUOTED = re.compile(r"""(?P<prefix>(?P<key_quote>["']?)(?P<key>[A-Za-z_][A-Za-z0-9_.-]*)(?P=key_quote)\s*[:=]\s*)(?P<value>[^\s"']+)""")


def _replace_quoted_secret(match: re.Match[str]) -> str:
    if not is_sensitive_key(match.group("key")):
        return match.group(0)
    quote = match.group("quote")
    return f"{match.group('prefix')}{quote}[REDACTED]{quote}"


def _replace_unquoted_secret(match: re.Match[str]) -> str:
    if not is_sensitive_key(match.group("key")):
        return match.group(0)
    return f"{match.group('prefix')}[REDACTED]"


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
    result = mask_secret_values_in_text(value).replace(SENSITIVE_VALUE_MASK, "[REDACTED]")
    result = _KEY_VALUE_QUOTED.sub(_replace_quoted_secret, result)
    return _KEY_VALUE_UNQUOTED.sub(_replace_unquoted_secret, result)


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
