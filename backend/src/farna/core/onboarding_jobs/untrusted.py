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
_REDACTED = "[REDACTED]"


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


def _line_end_offset(text: str, line_end: int, line: str) -> int:
    if line_end == -1:
        return len(text)
    if line.endswith("\r"):
        return line_end - 1
    return line_end


def _read_line(text: str, index: int) -> tuple[str, int, int]:
    line_end = text.find("\n", index)
    if line_end == -1:
        return text[index:], len(text), -1
    return text[index:line_end], line_end + 1, line_end


def _line_terminates_block(visible: str, stripped: str, key_indent: int) -> bool:
    return bool(stripped) and _indent_width(visible) <= key_indent and not stripped.startswith("-")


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
        end = _line_end_offset(text, line_end, line)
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
        line, next_index, line_end = _read_line(text, index)
        visible = line.rstrip("\r")
        stripped = visible.lstrip(" \t")
        if _line_terminates_block(visible, stripped, key_indent):
            break
        if not stripped and not seen_content:
            index = next_index
            continue
        if stripped and not seen_content:
            first_indent = visible[: _indent_width(visible)]
            seen_content = True
        end = _line_end_offset(text, line_end, line)
        index = next_index
    return end, first_indent


def _single_quoted_key(text: str, pos: int) -> tuple[int | None, str | None]:
    start = pos - 1
    while start >= 0 and text[start] != "\n" and pos - start <= _MAX_KEY_LEN:
        if text[start] == "'":
            if start - 1 >= 0 and text[start - 1] == "'":
                start -= 2
                continue
            break
        start -= 1
    if start < 0 or text[start] != "'" or pos - start <= 1:
        return None, None
    return start, text[start + 1 : pos].replace("''", "'")


def _double_quoted_key(text: str, pos: int) -> tuple[int | None, str | None]:
    start = pos - 1
    while start >= 0 and text[start] != '"' and text[start] != "\n" and pos - start <= _MAX_KEY_LEN:
        start -= 1
    if start < 0 or text[start] != '"' or pos - start <= 1:
        return None, None
    return start, text[start + 1 : pos]


def _bare_key(text: str, pos: int) -> tuple[int | None, str | None]:
    end = pos + 1
    while pos >= 0 and text[pos] in _BARE_KEY_CHARS and end - pos <= _MAX_KEY_LEN:
        pos -= 1
    key = text[pos + 1 : end]
    if not key or key[0] not in _KEY_START_CHARS:
        return None, None
    return pos + 1, key


def _find_key_before(text: str, separator_index: int) -> tuple[int | None, str | None]:
    pos = separator_index - 1
    while pos >= 0 and text[pos].isspace():
        pos -= 1
    if pos < 0:
        return None, None
    quote = text[pos]
    if quote == "'":
        return _single_quoted_key(text, pos)
    if quote == '"':
        return _double_quoted_key(text, pos)
    return _bare_key(text, pos)


def _key_indent(text: str, key_start: int) -> int:
    line_start = text.rfind("\n", 0, key_start) + 1
    return _indent_width(text[line_start:key_start])


def _is_value_whitespace(text: str, pos: int) -> bool:
    char = text[pos]
    if char in " \t":
        return True
    if not char.isspace() or char == "\n":
        return False
    if char != "\r":
        return True
    return not (pos + 1 < len(text) and text[pos + 1] == "\n")


def _skip_value_leading_space(text: str, value_start: int) -> int:
    while value_start < len(text) and _is_value_whitespace(text, value_start):
        value_start += 1
    return value_start


def _newline_after_separator(text: str, value_start: int) -> tuple[int, str]:
    if text[value_start] == "\n":
        return value_start, "\n"
    if text[value_start] == "\r" and value_start + 1 < len(text) and text[value_start + 1] == "\n":
        return value_start + 1, "\r\n"
    return -1, ""


def _redact_newline_value(text: str, key_start: int, newline_index: int, newline_text: str) -> tuple[int, str] | None:
    next_pos = newline_index + 1
    while next_pos < len(text) and text[next_pos] in " \t":
        next_pos += 1
    if next_pos < len(text) and text[next_pos] in "\"'[{":
        next_char = text[next_pos]
        if next_char in "\"'":
            end = _scan_quoted(text, next_pos, next_char)
            next_replacement = f"{next_char}{_REDACTED}{next_char}"
        else:
            end = _scan_container(text, next_pos)
            next_replacement = f'"{_REDACTED}"'
        replacement = newline_text + text[newline_index + 1 : next_pos] + next_replacement
        return end, replacement
    end, block_indent = _scan_indented_block(text, newline_index, _key_indent(text, key_start))
    if end == newline_index:
        return None
    return end, newline_text + block_indent + _REDACTED


def _extend_scalar_over_block(text: str, key_start: int, end: int) -> int:
    if end >= len(text):
        return end
    char = text[end]
    if char == "\n":
        newline_pos = end
    elif char == "\r" and end + 1 < len(text) and text[end + 1] == "\n":
        newline_pos = end + 1
    else:
        return end
    block_end, _ = _scan_indented_block(text, newline_pos, _key_indent(text, key_start))
    return block_end if block_end > newline_pos else end


def _redact_value_at(text: str, key_start: int, value_start: int) -> tuple[int, str] | None:
    char = text[value_start]
    newline_index, newline_text = _newline_after_separator(text, value_start)
    if newline_index != -1:
        return _redact_newline_value(text, key_start, newline_index, newline_text)
    if char in "\"'":
        return _scan_quoted(text, value_start, char), f"{char}{_REDACTED}{char}"
    if char in "[{":
        return _scan_container(text, value_start), f'"{_REDACTED}"'
    if char in "|>":
        return _scan_block_scalar(text, value_start), _REDACTED
    end = _scan_unquoted(text, value_start)
    return _extend_scalar_over_block(text, key_start, end), _REDACTED


def _sensitive_key_name(key: str) -> bool:
    return is_sensitive_key(key) or is_sensitive_key(key.replace("'", ""))


def _sensitive_key_start(text: str, index: int, last: int) -> int | None:
    key_start, key = _find_key_before(text, index)
    if key_start is None or key is None or key_start < last:
        return None
    if not _sensitive_key_name(key):
        return None
    return key_start


def _redact_at_separator(text: str, index: int, last: int) -> tuple[int, int, str] | None:
    key_start = _sensitive_key_start(text, index, last)
    if key_start is None:
        return None
    value_start = _skip_value_leading_space(text, index + 1)
    if value_start >= len(text):
        return None
    result = _redact_value_at(text, key_start, value_start)
    if result is None:
        return None
    end, replacement = result
    return end, value_start, replacement


def _redact_keyed_values(text: str) -> str:
    pieces: list[str] = []
    last = 0
    index = 0
    length = len(text)
    while index < length:
        if text[index] in ":=":
            match = _redact_at_separator(text, index, last)
            if match is not None:
                end, value_start, replacement = match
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
    def replace(match: re.Match[str]) -> str:
        return "<\\/untrusted-data>" if match.group(1) else "<\\untrusted-data>"

    return re.sub(r"(?i)<\s*(/\s*)?untrusted-data\b[^>]*>", replace, value)


def data_boundary(value: str, *, label: str = "content") -> str:
    """Delimit untrusted text as inert data under a safe label."""
    safe_label = re.sub(r"[^A-Za-z0-9_.-]", "_", label)
    return f'{DATA_START} label="{safe_label}"\n{_neutralise_markers(value)}\n{DATA_END}'


def redact_secrets(value: str) -> str:
    """Remove token-like credential values from text bound for audit."""
    result = mask_secret_values_in_text(value).replace(SENSITIVE_VALUE_MASK, _REDACTED)
    return _redact_keyed_values(result)


def mask_prompt_secrets(value: str) -> str:
    """Mask credential-shaped VALUES in untrusted prompt content.

    Prompt content is repository source code and task/tracker text, which
    legitimately contains identifiers such as ``api_key: str``,
    ``key=lambda item: ...`` and ``token_budget = 1000``. The keyed scrubber
    used for audit/log strings would treat those identifier keys as secrets and
    delete the value to end of line, silently corrupting the prompt. Only the
    high-confidence secret VALUE patterns are masked here.
    """
    return mask_secret_values_in_text(value).replace(SENSITIVE_VALUE_MASK, _REDACTED)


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
