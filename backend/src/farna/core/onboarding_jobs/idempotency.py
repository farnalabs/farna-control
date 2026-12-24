"""Idempotency keys and duplicate-side-effect detection for onboarding jobs."""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

from farna.core.onboarding_jobs.contracts import JobKind

OPERATIONS: Final[frozenset[str]] = frozenset({"run.create", "branch.push", "pr.create", "review.post"})


class DuplicateOperationError(RuntimeError):
    """Raised when a retry finds an already-completed side effect."""

    def __init__(self, *, key: str, operation: str, existing_id: str | None) -> None:
        self.key = key
        self.operation = operation
        self.existing_id = existing_id
        super().__init__(f"duplicate {operation} for idempotency key {key}; existing={existing_id or 'unknown'}")


@dataclass(frozen=True, slots=True)
class OperationRecord:
    key: str
    operation: str
    identifier: str | None = None


def operation_key(*, job: JobKind | str, target: str, operation: str, run_id: str) -> str:
    """Derive a stable key from trusted job/target/operation identifiers."""
    if operation not in OPERATIONS:
        raise ValueError(f"unsupported onboarding operation: {operation!r}")
    if not target.strip() or not run_id.strip():
        raise ValueError("target and run_id must be non-empty")
    material = "\0".join((JobKind(job).value, target.strip(), operation, run_id.strip()))
    return hashlib.sha256(material.encode()).hexdigest()


def reject_duplicate(records: Sequence[OperationRecord], key: str) -> None:
    """Fail closed and preserve the existing identifier on a retry."""
    for record in records:
        if record.key == key:
            raise DuplicateOperationError(key=key, operation=record.operation, existing_id=record.identifier)
