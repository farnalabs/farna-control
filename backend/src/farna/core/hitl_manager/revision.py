"""Composite HITL gate revision (ADR 076)."""

from __future__ import annotations

import hashlib
import uuid


def compute_gate_revision(input_hash: str | None, snapshot_id: str | uuid.UUID | None) -> str | None:
    """Return the sha256 hex digest of ``<input_hash>:<snapshot_id>``, or ``None``.

    ``None`` when either component is missing: callers must treat ``None`` as
    unequal to every value (fail closed), never as a shared equality.
    """
    if not isinstance(input_hash, str) or not input_hash:
        return None
    if snapshot_id is None:
        return None
    snapshot = str(snapshot_id)
    if not snapshot:
        return None
    return hashlib.sha256(f"{input_hash}:{snapshot}".encode()).hexdigest()
