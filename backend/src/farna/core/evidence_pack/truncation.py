"""Bounded retention and the truncation descriptor for a run's evidence pack (FAR-3161).

A run-scoped evidence pack embeds ONE run's audit events in ascending
``(created_at, id)`` order, capped so a single bundle file stays bounded. The
cap must not silently discard the events an auditor most needs: a long run's
NEWEST events carry its terminal HITL gate decisions (``hitl.gate_decided``,
FAR-3152), and a decision written at decision time is the run's own governance
evidence.

Retention therefore keeps the NEWEST events and ALWAYS keeps every terminal
decision event regardless of age. When anything is dropped, the exporter emits a
signed, machine-readable truncation descriptor naming:

* which end was dropped (``dropped_end="oldest"``);
* how many events were dropped, retained and existed in total;
* the ANCHOR the retained segment is verified from —
  ``first_retained_id`` plus ``first_retained_previous_hash``, the recorded
  predecessor hash the ``scope="run"`` chain walk re-anchors the first included
  event on;
* how many retained events sit outside the contiguous newest suffix because
  they were pinned terminal decisions (``pinned_event_count`` /
  ``pinned_event_types``) — the retained set is not a clean suffix when a
  decision older than the window is kept.

Dropping the oldest prefix keeps a ``scope="run"`` chain verifiable because that
walk re-anchors each event on its recorded predecessor and counts interleaved
gaps; the descriptor states the boundary rather than hiding it. Verification is
NOT weakened: the descriptor is covered by the manifest signature and is
cross-checked against the retained events file (count, first id and first
predecessor), so a pack cannot claim a truncation it did not perform or an
anchor the retained segment does not use.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping
from typing import Any

__all__ = [
    "DROPPED_END_OLDEST",
    "TERMINAL_DECISION_EVENT_TYPES",
    "EventRetainer",
]

#: The end of the event sequence the exporter drops when a run exceeds the cap.
#: The newest events are retained, so the oldest events are what go — except the
#: terminal decisions retained by type (``pinned_event_count`` names those
#: exemptions, so a reader never assumes the retained set is a clean suffix).
DROPPED_END_OLDEST = "oldest"

#: Event types a run-scoped pack ALWAYS retains, even when they fall in the
#: dropped oldest prefix. A terminal HITL gate decision is the run's own
#: governance evidence, so it must survive the cap (FAR-3161). The vocabulary
#: is additive: a new terminal decision event type is added here when it lands.
TERMINAL_DECISION_EVENT_TYPES: frozenset[str] = frozenset({"hitl.gate_decided"})


def _pin_key(event: Mapping[str, Any], index: int) -> str:
    """A stable key for a pinned event (its id, or its stream position)."""
    event_id = event.get("id")
    if event_id is None:
        return f"#{index}"
    return str(event_id)


class EventRetainer:
    """Accumulate one run's events, bounded to the newest *max_events*.

    Memory stays bounded: only a ``max_events`` window of the newest events and
    the terminal decision events seen are held, however long the stream is.
    ``finish`` returns the retained events in their original stream order plus a
    truncation descriptor when anything was dropped (``None`` when the run fits
    inside the cap, so its manifest keeps its historical shape byte-for-byte).
    """

    def __init__(self, *, max_events: int) -> None:
        if max_events < 1:
            raise ValueError("max_events must be at least 1")
        self._max_events = max_events
        self._window: deque[tuple[int, dict[str, Any]]] = deque(maxlen=max_events)
        self._pinned: dict[str, tuple[int, dict[str, Any]]] = {}
        self._seen = 0

    def add(self, event: Mapping[str, Any]) -> None:
        """Record the next event in stream order."""
        index = self._seen
        self._seen += 1
        record = dict(event)
        self._window.append((index, record))
        if record.get("event_type") in TERMINAL_DECISION_EVENT_TYPES:
            self._pinned[_pin_key(record, index)] = (index, record)
            if len(self._pinned) > self._max_events:
                # Pathological: more terminal decisions than the whole cap.
                # Keep the newest ones; the cap still bounds memory.
                self._pinned.pop(next(iter(self._pinned)))

    def finish(self) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
        """Return ``(retained_events, truncation_descriptor_or_None)``."""
        retained, pinned_extra = self._merge()
        ordered = [record for _, record in retained]
        dropped = self._seen - len(ordered)
        if dropped <= 0:
            return ordered, None
        return ordered, _descriptor(ordered, dropped=dropped, total=self._seen, pinned_extra=pinned_extra)

    def _merge(self) -> tuple[list[tuple[int, dict[str, Any]]], list[tuple[int, dict[str, Any]]]]:
        """Merge the newest window with decision events pinned outside it."""
        window = list(self._window)
        window_indexes = {index for index, _ in window}
        pinned_extra = [(index, record) for index, record in self._pinned.values() if index not in window_indexes]
        # Pinned decisions take priority: the window yields as much room as they
        # need, so a retained junction always keeps its terminal decisions.
        budget = max(0, self._max_events - len(pinned_extra))
        kept_window = window[-budget:] if budget else []
        retained = sorted([*kept_window, *pinned_extra], key=lambda item: item[0])
        return retained, pinned_extra


def _descriptor(
    ordered: list[dict[str, Any]],
    *,
    dropped: int,
    total: int,
    pinned_extra: list[tuple[int, dict[str, Any]]],
) -> dict[str, Any]:
    """Build the signed truncation descriptor for a retained event list."""
    # ``dropped > 0`` guarantees a non-empty retained list (the window is at
    # least one event whenever anything was seen), so the first entry exists.
    first = ordered[0]
    return {
        "dropped_end": DROPPED_END_OLDEST,
        "dropped_event_count": dropped,
        "retained_event_count": len(ordered),
        "total_event_count": total,
        "first_retained_id": first.get("id"),
        "first_retained_previous_hash": first.get("previous_hash"),
        "pinned_event_count": len(pinned_extra),
        "pinned_event_types": sorted({str(record.get("event_type")) for _, record in pinned_extra}),
    }
