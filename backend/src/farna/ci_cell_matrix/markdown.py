from __future__ import annotations

from collections.abc import Sequence


def markdown_cell(value: str | None, fallback: str = "-") -> str:
    text = fallback if value is None or not str(value).strip() else str(value)
    return text.replace("\\", "\\\\").replace("|", "\\|").replace("\r", " ").replace("\n", " ").strip()


def markdown_row(cells: Sequence[object]) -> str:
    return "| " + " | ".join(str(cell) for cell in cells) + " |"


def markdown_table(headers: Sequence[str], rows: Sequence[Sequence[object]]) -> list[str]:
    return [markdown_row(headers), markdown_row(["---" for _ in headers]), *(markdown_row(row) for row in rows)]


__all__ = ["markdown_cell", "markdown_row", "markdown_table"]
