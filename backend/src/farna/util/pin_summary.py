"""Shared shape validation for snapshot pin-summary JSON envelopes."""

from __future__ import annotations

from typing import Any


def parse_pin_summary(raw: Any, *, entries_key: str) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    entries = raw.get(entries_key)
    if not isinstance(entries, dict):
        return None
    return raw


def pin_entry_for_node(pins: Any, node_id: str, *, entries_key: str) -> dict[str, Any] | None:
    parsed = parse_pin_summary(pins, entries_key=entries_key)
    if parsed is None:
        return None
    entry = parsed[entries_key].get(str(node_id))
    return entry if isinstance(entry, dict) else None
