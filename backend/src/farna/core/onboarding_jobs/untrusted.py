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
_KEY_VALUE_PREFIX = re.compile(
    r"""(?P<prefix>(?:
        "(?P<double_key>[^"\n]+)"
        |'(?P<single_key>[^'\n]+)'
        |(?P<bare_key>[A-Za-z0-9_][A-Za-z0-9_.-]*)
    )[ \t]*[:=][ \t]*)""",
    re.VERBOSE,
)


def _scan_quoted(text: str, start: int, quote: str) -> int:
    index = start + 1
    while index < len(text):
        if quote == "'":
            if text[index] == "'" and index + 1 < len(text) and text[index + 1] == "'":
                index += 2
            elif text[index] == "'":
                return index + 1
            else:
                index += 1
        elif text[index] == "\\":
            index += 2
        elif text[index] == quote:
            return index + 1
        else:
            index += 1
    return len(text)


def _scan_container(text: str, start: int) -> int:
    pairs = {"[": "]", "{": "}"}
    stack = [pairs[text[start]]]
    index = start + 1
    while index < len(text) and stack:
        char = text[index]
        if char in "\"'":
            index = _scan_quoted(text, index, char)
            continue
        if char in pairs:
            stack.append(pairs[char])
        elif char == stack[-1]:
            stack.pop()
        index += 1
    return index


def _scan_block_scalar(text: str, start: int) -> int:
    newline = text.find("\n", start)
    if newline == -1:
        return len(text)
    line_start = text.rfind("\n", 0, start) + 1
    key_indent = len(text[line_start:start]) - len(text[line_start:start].lstrip(" "))
    index = newline + 1
    end = newline
    while index < len(text):
        line_end = text.find("\n", index)
        line = text[index:] if line_end == -1 else text[index:line_end]
        visible = line.rstrip("\r")
        stripped = visible.lstrip(" ")
        if stripped and len(visible) - len(stripped) <= key_indent:
            break
        end = len(text) if line_end == -1 else line_end - 1 if line.endswith("\r") else line_end
        index = len(text) if line_end == -1 else line_end + 1
    return end


def _scan_unquoted(text: str, start: int) -> int:
    index = start
    while index < len(text) and text[index] not in "\r\n":
        index += 1
    return index


def _scan_indented_block(text: str, newline_index: int, key_indent: int) -> tuple[int, int]:
    index = newline_index + 1
    end = newline_index
    first_indent = 0
    while index < len(text):
        line_end = text.find("\n", index)
        line = text[index:] if line_end == -1 else text[index:line_end]
        visible = line.rstrip("\r")
        stripped = visible.lstrip(" ")
        if stripped and len(visible) - len(stripped) <= key_indent:
            break
        if stripped and end == newline_index:
            first_indent = len(visible) - len(stripped)
        end = len(text) if line_end == -1 else line_end - 1 if line.endswith("\r") else line_end
        index = len(text) if line_end == -1 else line_end + 1
    return end, first_indent


def _redact_keyed_values(text: str) -> str:
    pieces: list[str] = []
    last = 0
    for match in _KEY_VALUE_PREFIX.finditer(text):
        key = match.group("double_key") or match.group("single_key") or match.group("bare_key")
        if match.start() < last or not key or not is_sensitive_key(key):
            continue
        start = match.end()
        if start >= len(text):
            continue
        char = text[start]
        newline_index = -1
        newline_text = ""
        if char == "\n":
            newline_index, newline_text = start, "\n"
        elif char == "\r" and start + 1 < len(text) and text[start + 1] == "\n":
            newline_index, newline_text = start + 1, "\r\n"
        if newline_index != -1:
            line_start = text.rfind("\n", 0, match.start()) + 1
            key_line = text[line_start : match.start()]
            key_indent = len(key_line) - len(key_line.lstrip(" "))
            end, block_indent = _scan_indented_block(text, newline_index, key_indent)
            if end == newline_index:
                continue
            replacement = newline_text + (" " * block_indent) + "[REDACTED]"
        elif char in "\"'":
            end = _scan_quoted(text, start, char)
            replacement = f"{char}[REDACTED]{char}"
        elif char in "[{":
            end = _scan_container(text, start)
            replacement = '"[REDACTED]"'
        elif char in "|>":
            end = _scan_block_scalar(text, start)
            replacement = "[REDACTED]"
        else:
            value_start = start
            if char.isspace():
                while start < len(text) and text[start].isspace() and text[start] != "\n" and not (text[start] == "\r" and start + 1 < len(text) and text[start + 1] == "\n"):
                    start += 1
            end = _scan_unquoted(text, start)
            replacement = text[value_start:start] + "[REDACTED]"
        pieces.append(text[last:start])
        pieces.append(replacement)
        last = end
    if last == 0:
        return text
    pieces.append(text[last:])
    return "".join(pieces)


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
    return _redact_keyed_values(result)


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
