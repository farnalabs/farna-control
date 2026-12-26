from __future__ import annotations

from collections.abc import Sequence


def markdown_cell(value: str | None, fallback: str = "-") -> str:
    text = fallback if value is None or not str(value).strip() else str(value)
    return text.replace("\\", "\\\\").replace("|", "\\|").replace("\r", " ").replace("\n", " ").strip()


def markdown_row(cells: Sequence[object]) -> str:
    return "| " + " | ".join(str(cell) for cell in cells) + " |"


def markdown_table(headers: Sequence[str], rows: Sequence[Sequence[object]]) -> list[str]:
    return [markdown_row(headers), markdown_row(["---" for _ in headers]), *(markdown_row(row) for row in rows)]


def extract_marked_block(text: str, begin: str, end: str, error_type: type[Exception]) -> str:
    begin_count = text.count(begin)
    end_count = text.count(end)
    if begin_count != 1 or end_count != 1:
        raise error_type(f"expected exactly one {begin} and one {end} marker, found {begin_count} begin and {end_count} end")
    start = text.index(begin)
    stop = text.index(end)
    if stop <= start:
        raise error_type(f"{end} must appear after {begin}")
    return text[start : stop + len(end)]


def apply_marked_block(text: str, begin: str, end: str, replacement: str, error_type: type[Exception]) -> str:
    current = extract_marked_block(text, begin, end, error_type)
    return text.replace(current, replacement, 1)


def marked_block_problems(
    text: str,
    begin: str,
    end: str,
    expected: str,
    drift_message: str,
    error_type: type[Exception],
) -> list[str]:
    try:
        current = extract_marked_block(text, begin, end, error_type)
    except Exception as exc:
        if isinstance(exc, error_type):
            return [str(exc)]
        raise
    if current != expected:
        return [drift_message]
    return []


__all__ = [
    "apply_marked_block",
    "extract_marked_block",
    "markdown_cell",
    "markdown_row",
    "markdown_table",
    "marked_block_problems",
]
