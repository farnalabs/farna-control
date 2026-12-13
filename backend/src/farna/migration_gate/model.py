"""Immutable value types shared by the migration gate and its stop classifier.

Importing this module has no Alembic, git or database dependency.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


class GateError(RuntimeError):
    """A usage or environment fault: the gate could not reach a verdict."""


@dataclass(frozen=True)
class Violation:
    """One rejected migration operation, with the exact remedy."""

    path: str
    revision: str
    operation: str
    detail: str
    remedy: str
    lineno: int | None = None

    def render(self) -> str:
        location = f"{self.path}:{self.lineno}" if self.lineno else self.path
        return f"  {location}  [{self.revision}] {self.operation}\n      {self.detail}\n      remedy: {self.remedy}"


@dataclass(frozen=True)
class RecordedOp:
    """One ``op.*`` call, as resolved at execution time."""

    name: str
    args: tuple[Any, ...]
    kwargs: dict[str, Any]
    lineno: int
    filename: str
