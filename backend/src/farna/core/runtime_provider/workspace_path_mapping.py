from __future__ import annotations

import posixpath
import re
import shlex

from farna.core.runtime_provider.workspace_layout import CONTROL_HOME, is_reserved_control_path

_HOME_FOLLOW_CHARS = frozenset("/\\ \t\r\n\"'`;|&()<>")
_WINDOWS_TOKEN_DELIMITERS = frozenset(" \t\r\n\"'`;|&()<>")
_POSIX_TOKEN_DELIMITERS = frozenset(" \t\r\n\"'`;|&()<>")


def normalise_logical_path(value: str) -> str:
    return posixpath.normpath(value.replace("\\", "/"))


def select_logical_root(normalized: str, roots: tuple[tuple[str, str], ...]) -> tuple[str, str] | None:
    if is_reserved_control_path(normalized):
        for logical_root, target_root in roots:
            if logical_root == CONTROL_HOME:
                return logical_root, target_root
    for logical_root, target_root in sorted(roots, key=lambda entry: len(entry[0]), reverse=True):
        if normalized == logical_root or normalized.startswith(logical_root + "/"):
            return logical_root, target_root
    return None


def map_logical_value(value: str, roots: tuple[tuple[str, str], ...], platform: str) -> str | None:
    normalized = normalise_logical_path(value)
    matched = select_logical_root(normalized, roots)
    if matched is None:
        return None
    logical_root, target_root = matched
    return mapped_path(target_root, normalized[len(logical_root) :], platform)


def reference_boundary_ok(text: str, index: int, logical_root: str) -> bool:
    if index > 0 and (text[index - 1].isalnum() or text[index - 1] in "_/.-"):
        return False
    end = index + len(logical_root)
    return end >= len(text) or text[end] in _HOME_FOLLOW_CHARS


def home_token_end(text: str, start: int, delimiters: frozenset[str]) -> int:
    end = start
    while end < len(text) and text[end] not in delimiters:
        end += 1
    return end


def mapped_path(target_path: str, suffix: str, platform: str) -> str:
    if not suffix:
        return target_path
    if platform == "win32":
        return target_path.rstrip("\\/") + suffix.replace("/", "\\")
    return target_path.rstrip("/") + suffix


def escape_posix_double_quoted(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$").replace("`", "\\`")


def advance_posix_quote_state(text: str, index: int, quote: str | None) -> tuple[str | None, int]:
    char = text[index]
    if quote == "'":
        return (None if char == "'" else quote), index + 1
    if quote == '"':
        if char == "\\" and index + 1 < len(text):
            return quote, index + 2
        return (None if char == '"' else quote), index + 1
    if char in ("'", '"'):
        return char, index + 1
    return quote, index + 1


def advance_quote_state(text: str, index: int, quote: str | None, platform: str) -> tuple[str | None, int]:
    if platform == "win32":
        char = text[index]
        if char == '"':
            return (None if quote == '"' else '"'), index + 1
        return quote, index + 1
    return advance_posix_quote_state(text, index, quote)


def _mapped_logical_token(
    text: str,
    index: int,
    logical_root: str,
    token_end: int,
    roots: tuple[tuple[str, str], ...],
    platform: str,
) -> str | None:
    raw_suffix = text[index + len(logical_root) : token_end]
    normalized = posixpath.normpath(logical_root + raw_suffix.replace("\\", "/"))
    matched = select_logical_root(normalized, roots)
    if matched is None:
        return None
    selected_root, target_root = matched
    return mapped_path(target_root, normalized[len(selected_root) :], platform)


def _replace_logical_reference(
    text: str,
    index: int,
    logical_root: str,
    roots: tuple[tuple[str, str], ...],
    platform: str,
    quote: str | None,
) -> tuple[str, int]:
    suffix_start = index + len(logical_root)
    delimiters = _WINDOWS_TOKEN_DELIMITERS if platform == "win32" else _POSIX_TOKEN_DELIMITERS
    token_end = home_token_end(text, suffix_start, delimiters)
    mapped = _mapped_logical_token(text, index, logical_root, token_end, roots, platform)
    raw_token = text[index:token_end]
    if mapped is None or mapped == raw_token:
        return raw_token, token_end
    if platform == "win32":
        return (mapped if quote == '"' else f'"{mapped}"'), token_end
    if quote == '"':
        replaced = escape_posix_double_quoted(mapped)
    elif quote == "'":
        replaced = mapped.replace("'", "'\\''")
    else:
        replaced = shlex.quote(mapped)
    return replaced, token_end


def rewrite_logical_references(text: str, roots: tuple[tuple[str, str], ...], platform: str) -> str:
    if not any(logical_root in text for logical_root, _target_root in roots):
        return text
    ordered_roots = tuple(sorted(roots, key=lambda entry: len(entry[0]), reverse=True))
    result: list[str] = []
    index = 0
    length = len(text)
    quote: str | None = None
    while index < length:
        new_quote, new_index = advance_quote_state(text, index, quote, platform)
        quote = new_quote
        if new_index > index + 1:
            result.append(text[index:new_index])
            index = new_index
            continue
        matched = next(
            (logical_root for logical_root, _target_root in ordered_roots if text.startswith(logical_root, index) and reference_boundary_ok(text, index, logical_root)),
            None,
        )
        if matched is not None:
            replaced, index = _replace_logical_reference(text, index, matched, ordered_roots, platform, quote)
            result.append(replaced)
            continue
        result.append(text[index])
        index += 1
    return "".join(result)


def map_logical_paths_in_plain_text(text: str, roots: tuple[tuple[str, str], ...], platform: str) -> str:
    ordered_roots = tuple(sorted(roots, key=lambda entry: len(entry[0]), reverse=True))
    pattern = re.compile(r"(?<![\w/.-])(" + "|".join(re.escape(root) for root, _ in ordered_roots) + r")(?![\w@+-]|\.(?=[\w-]))((?:/[A-Za-z0-9._@+-]*)*)")
    return pattern.sub(lambda match: _mapped_plain_reference(match, ordered_roots, platform), text)


def _mapped_plain_reference(match: re.Match[str], roots: tuple[tuple[str, str], ...], platform: str) -> str:
    root = match.group(1)
    suffix = str(match.group(2))
    trimmed = suffix.rstrip(".")
    trailing = suffix[len(trimmed) :]
    normalized = posixpath.normpath(root + trimmed.replace("\\", "/"))
    matched = select_logical_root(normalized, roots)
    if matched is None:
        return match.group(0)
    selected_root, target_root = matched
    return mapped_path(target_root, normalized[len(selected_root) :], platform) + trailing
