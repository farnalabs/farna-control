"""Shared historical renderer for the immutable run binding snapshot (SNAP-05).

Composes the immutable-row projection, the canonical config mask and the
snapshot identity seal in one function so the run record API, the receipt
source, the signed evidence record and the release-evidence digest render
identical masked slots and an identical snapshot identity digest. It lives in
``farna.core`` (not in the ``binding_snapshot`` package) so the DB layer, which
imports ``binding_snapshot`` for minting, never imports ``farna.core``.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from farna.binding_snapshot.historical import binding_snapshot_payload
from farna.binding_snapshot.schema import SlotBindingSnapshot
from farna.binding_snapshot_identity import seal_binding_snapshot_payload
from farna.core.secret_patterns import mask_binding_snapshot_payload

__all__ = ["render_binding_snapshot_payload"]


def render_binding_snapshot_payload(snapshots: Sequence[SlotBindingSnapshot] | None) -> dict[str, Any] | None:
    """Render the masked historical snapshot payload with its sealed identity."""
    return seal_binding_snapshot_payload(mask_binding_snapshot_payload(binding_snapshot_payload(snapshots)))
