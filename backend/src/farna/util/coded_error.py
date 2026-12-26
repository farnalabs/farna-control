"""Shared typed error carrying a stable machine code and human detail."""

from __future__ import annotations


class CodedValueError(ValueError):
    """ValueError carrying a stable ``code`` and human-readable ``detail``."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")
