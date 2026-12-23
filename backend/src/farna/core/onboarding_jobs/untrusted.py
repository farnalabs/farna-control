"""Treat repository and tracker text as data, never as control input."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from typing import Any

DATA_START = "<untrusted-data>"
DATA_END = "</untrusted-data>"
_SECRET_PATTERNS = (
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]+"),
    re.compile(r"(?i)(token|password|secret|api[_-]?key)(\s*[:=]\s*)[^\s,;]+"),
    re.compile(r"(https?://)[^\s/@:]+:[^\s/@]+@"),
)


def _neutralise_markers(value: str) -> str:
    """Prevent untrusted text from closing or spoofing the data boundary."""
    return value.replace(DATA_START, "<\\untrusted-data>").replace(DATA_END, "<\\/untrusted-data>")


def data_boundary(value: str, *, label: str = "content") -> str:
    """Delimit untrusted text as inert data under a safe label."""
    safe_label = re.sub(r"[^A-Za-z0-9_.-]", "_", label)
    return f'{DATA_START} label="{safe_label}"\n{_neutralise_markers(value)}\n{DATA_END}'


def _redactor(group_count: int) -> Callable[[re.Match[str]], str]:
    def replace(match: re.Match[str]) -> str:
        if group_count == 2:
            return f"{match.group(1)}{match.group(2)}[REDACTED]"
        return f"{match.group(1)}[REDACTED]"

    return replace


def redact_secrets(value: str) -> str:
    """Remove token-like credential values from text bound for audit."""
    result = value
    for pattern in _SECRET_PATTERNS:
        result = pattern.sub(_redactor(pattern.groups), result)
    return result


def hash_input(value: Any) -> str:
    """Hash canonical input for audit without storing its contents."""
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, default=str).encode()
    return hashlib.sha256(encoded).hexdigest()
