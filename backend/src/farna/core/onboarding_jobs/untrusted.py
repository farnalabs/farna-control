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
_BARE_KEY_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.-")
_KEY_START_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_")
_MAX_KEY_LEN = 128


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


def _indent_width(value: str) -> int:
    return len(value) - len(value.lstrip(" \t"))


def _scan_block_scalar(text: str, start: int) -> int:
    newline = text.find("\n", start)
    if newline == -1:
        return len(text)
    line_start = text.rfind("\n", 0, start) + 1
    key_indent = _indent_width(text[line_start:start])
    index = newline + 1
    end = newline
    while index < len(text):
        line_end = text.find("\n", index)
        line = text[index:] if line_end == -1 else text[index:line_end]
        visible = line.rstrip("\r")
        stripped = visible.lstrip(" \t")
        if stripped and _indent_width(visible) <= key_indent:
            break
        end = len(text) if line_end == -1 else line_end - 1 if line.endswith("\r") else line_end
        index = len(text) if line_end == -1 else line_end + 1
    return end


def _scan_unquoted(text: str, start: int) -> int:
    index = start
    while index < len(text) and text[index] not in "\r\n":
        index += 1
    return index


def _scan_indented_block(text: str, newline_index: int, key_indent: int) -> tuple[int, str]:
    index = newline_index + 1
    end = newline_index
    first_indent = ""
    seen_content = False
    while index < len(text):
        line_end = text.find("\n", index)
        line = text[index:] if line_end == -1 else text[index:line_end]
        visible = line.rstrip("\r")
        stripped = visible.lstrip(" \t")
        if stripped and _indent_width(visible) <= key_indent and not stripped.startswith("-"):
            break
        if stripped:
            if not seen_content:
                first_indent = visible[: _indent_width(visible)]
                seen_content = True
            end = len(text) if line_end == -1 else line_end - 1 if line.endswith("\r") else line_end
        elif seen_content:
            end = len(text) if line_end == -1 else line_end - 1 if line.endswith("\r") else line_end
        index = len(text) if line_end == -1 else line_end + 1
    return end, first_indent


def _find_key_before(text: str, separator_index: int) -> tuple[int | None, str | None]:
    pos = separator_index - 1
    while pos >= 0 and text[pos].isspace():
        pos -= 1
    if pos < 0:
        return None, None
    quote = text[pos]
    if quote == "'":
        start = pos - 1
        while start >= 0 and text[start] != "\n" and pos - start <= _MAX_KEY_LEN:
            if text[start] == "'":
                if start - 1 >= 0 and text[start - 1] == "'":
                    start -= 2
                    continue
                break
            start -= 1
        if start < 0 or text[start] != quote or pos - start <= 1:
            return None, None
        return start, text[start + 1 : pos].replace("''", "'")
    if quote in "\"'":
        start = pos - 1
        while start >= 0 and text[start] != quote and text[start] != "\n" and pos - start <= _MAX_KEY_LEN:
            start -= 1
        if start < 0 or text[start] != quote or pos - start <= 1:
            return None, None
        return start, text[start + 1 : pos]
    end = pos + 1
    while pos >= 0 and text[pos] in _BARE_KEY_CHARS and end - pos <= _MAX_KEY_LEN:
        pos -= 1
    key = text[pos + 1 : end]
    if not key or key[0] not in _KEY_START_CHARS:
        return None, None
    return pos + 1, key


def _redact_keyed_values(text: str) -> str:
    pieces: list[str] = []
    last = 0
    index = 0
    length = len(text)
    while index < length:
        if text[index] in ":=":
            key_start, key = _find_key_before(text, index)
            if key_start is not None and key is not None and key_start >= last and (is_sensitive_key(key) or is_sensitive_key(key.replace("'", ""))):
                value_start = index + 1
                while value_start < length:
                    char = text[value_start]
                    if char in " \t" or (char.isspace() and char != "\n" and not (char == "\r" and value_start + 1 < length and text[value_start + 1] == "\n")):
                        value_start += 1
                    else:
                        break
                if value_start >= length:
                    index += 1
                    continue
                char = text[value_start]
                newline_index = -1
                newline_text = ""
                if char == "\n":
                    newline_index, newline_text = value_start, "\n"
                elif char == "\r" and value_start + 1 < length and text[value_start + 1] == "\n":
                    newline_index, newline_text = value_start + 1, "\r\n"
                if newline_index != -1:
                    next_pos = newline_index + 1
                    while next_pos < length and text[next_pos] in " \t":
                        next_pos += 1
                    if next_pos < length and text[next_pos] in "\"'[{":
                        next_char = text[next_pos]
                        if next_char in "\"'":
                            end = _scan_quoted(text, next_pos, next_char)
                            next_replacement = f"{next_char}[REDACTED]{next_char}"
                        else:
                            end = _scan_container(text, next_pos)
                            next_replacement = '"[REDACTED]"'
                        replacement = newline_text + text[newline_index + 1 : next_pos] + next_replacement
                    else:
                        line_start = text.rfind("\n", 0, key_start) + 1
                        key_line = text[line_start:key_start]
                        key_indent = _indent_width(key_line)
                        end, block_indent = _scan_indented_block(text, newline_index, key_indent)
                        if end == newline_index:
                            index += 1
                            continue
                        replacement = newline_text + block_indent + "[REDACTED]"
                elif char in "\"'":
                    end = _scan_quoted(text, value_start, char)
                    replacement = f"{char}[REDACTED]{char}"
                elif char in "[{":
                    end = _scan_container(text, value_start)
                    replacement = '"[REDACTED]"'
                elif char in "|>":
                    end = _scan_block_scalar(text, value_start)
                    replacement = "[REDACTED]"
                else:
                    end = _scan_unquoted(text, value_start)
                    if end < length and (text[end] == "\n" or (text[end] == "\r" and end + 1 < length and text[end + 1] == "\n")):
                        newline_pos = end if text[end] == "\n" else end + 1
                        line_start = text.rfind("\n", 0, key_start) + 1
                        key_indent = _indent_width(text[line_start:key_start])
                        block_end, _ = _scan_indented_block(text, newline_pos, key_indent)
                        if block_end > newline_pos:
                            end = block_end
                    replacement = "[REDACTED]"
                pieces.append(text[last:value_start])
                pieces.append(replacement)
                last = end
                index = end
                continue
        index += 1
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
