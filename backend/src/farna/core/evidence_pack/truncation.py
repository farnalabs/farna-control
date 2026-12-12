"""Bounded retention and the truncation descriptor for a run's evidence pack (FAR-3161).

A run-scoped evidence pack embeds ONE run's audit events in ascending
``(created_at, id)`` order, capped so a single bundle file stays bounded. The
cap must not silently discard the events an auditor most needs: a long run's
NEWEST events are its most recent state, and a terminal HITL gate decision
(``hitl.gate_decided``, FAR-3152) is the run's own governance evidence wherever
it falls in the stream.

Retention therefore keeps the NEWEST events and ALWAYS keeps terminal decision
events regardless of age: pinned decisions are retained first, the remaining
budget is filled from the newest unpinned events, and the cap is never exceeded.
When more pinned decisions than the cap exist, the newest ``cap`` of them are
kept and the older ones dropped — so a pinned event is never dropped while an
older pinned event, or any unpinned event, is retained.

The pin is DORMANT until FAR-3152 (in review) lands the ``hitl.gate_decided``
event type: until that merges, no event carries that type, so the retainer's
newest-N behaviour is the live part and the pinned-event path is forward-looking.
The vocabulary is additive — a new terminal decision event type is added to
``TERMINAL_DECISION_EVENT_TYPES`` when it lands.

When anything is dropped, the exporter emits a signed, machine-readable
truncation descriptor naming:

* which end was dropped — ``dropped_end="oldest"`` for a clean oldest-prefix
  drop, or ``dropped_end="mixed"`` when the retained set is NOT a contiguous
  newest suffix (a pinned decision kept ahead of a dropped younger event, or
  more pinned decisions than the cap);
* how many events were dropped, retained and existed in total;
* the ANCHOR the retained segment is verified from —
  ``first_retained_id`` plus ``first_retained_previous_hash``, the recorded
  predecessor hash the ``scope="run"`` chain walk re-anchors the first included
  event on;
* how many retained events sit outside the contiguous newest suffix because
  they were pinned terminal decisions (``pinned_event_count`` /
  ``pinned_event_types``).

What verification proves about the descriptor is bounded. It is covered by the
manifest signature, so it cannot be altered without breaking the signature, and
it is cross-checked for CONSISTENCY against the retained events file (the
retained count, the first event's id and the recorded predecessor hash). It is
an exporter's signed assertion of what it dropped; it does NOT prove the stated
loss is correct — ``dropped_event_count``, ``total_event_count`` and the
``pinned_*`` fields are signed but are not independently verifiable against any
external truth. The marker is still worth carrying: it is signed, and it cannot
contradict the bytes the pack actually retains.

Dropping the oldest prefix keeps a ``scope="run"`` chain verifiable because that
walk re-anchors each event on its recorded predecessor and counts interleaved
gaps. A run-scoped chain's ``gaps`` count now reflects exporter truncation as
well as genuinely interleaved events: dropping interior events leaves
predecessor discontinuities the walk records as gaps.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping
from typing import Any

__all__ = [
    "DROPPED_END_MIXED",
    "DROPPED_END_OLDEST",
    "DROPPED_END_VALUES",
    "TERMINAL_DECISION_EVENT_TYPES",
    "EventRetainer",
]

#: The end of the event sequence the exporter drops when a run exceeds the cap.
#: The newest events are retained, so a clean drop is the oldest prefix.
DROPPED_END_OLDEST = "oldest"

#: A drop that is NOT a contiguous oldest prefix — the retained set mixes an
#: older pinned decision with a newer dropped event, or the pinned decisions
#: alone exceeded the cap (so newer unpinned events were dropped while older
#: pinned ones were kept). Labelling such a drop ``"oldest"`` would be false.
DROPPED_END_MIXED = "mixed"

#: The accepted ``dropped_end`` vocabulary. Both are truthful descriptions of a
#: drop; the verifier rejects anything else.
DROPPED_END_VALUES: frozenset[str] = frozenset({DROPPED_END_OLDEST, DROPPED_END_MIXED})

#: Event types a run-scoped pack ALWAYS retains, even when they fall outside the
#: newest-N suffix. A terminal HITL gate decision is the run's own governance
#: evidence, so it must survive the cap (FAR-3161). Introduced by FAR-3152 (in
#: review); the vocabulary is additive — a new terminal decision event type is
#: added here when it lands.
TERMINAL_DECISION_EVENT_TYPES: frozenset[str] = frozenset({"hitl.gate_decided"})


def _pin_key(event: Mapping[str, Any], index: int) -> str:
    """A stable key for a pinned event (its id, or its stream position)."""
    event_id = event.get("id")
    if event_id is None:
        return f"#{index}"
    return str(event_id)


class EventRetainer:
    """Accumulate one run's events, bounded to the newest *max_events*.

    Memory stays bounded: only a ``max_events`` window of the newest UNPINNED
    events and at most ``max_events`` pinned terminal decisions are held,
    however long the stream is. ``finish`` returns the retained events in their
    original stream order plus a truncation descriptor when anything was dropped
    (``None`` when the run fits inside the cap, so its manifest keeps its
    historical shape byte-for-byte).
    """

    def __init__(self, *, max_events: int) -> None:
        if max_events < 1:
            raise ValueError("max_events must be at least 1")
        self._max_events = max_events
        # Pinned decisions are held separately from the newest-unpinned window,
        # so filling the window can never evict a pinned one (the FAR-3161 bug).
        self._newest_unpinned: deque[tuple[int, dict[str, Any]]] = deque(maxlen=max_events)
        self._pinned: dict[str, tuple[int, dict[str, Any]]] = {}
        self._seen = 0

    def add(self, event: Mapping[str, Any]) -> None:
        """Record the next event in stream order."""
        index = self._seen
        self._seen += 1
        record = dict(event)
        if record.get("event_type") in TERMINAL_DECISION_EVENT_TYPES:
            self._pinned[_pin_key(record, index)] = (index, record)
            if len(self._pinned) > self._max_events:
                # Pathological: more terminal decisions than the whole cap. Keep
                # the newest ones (insertion order is stream order); the cap still
                # bounds memory.
                self._pinned.pop(next(iter(self._pinned)))
            return
        self._newest_unpinned.append((index, record))

    def finish(self) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
        """Return ``(retained_events, truncation_descriptor_or_None)``."""
        retained, pinned_outside = self._retain()
        ordered = [record for _, record in retained]
        dropped = self._seen - len(ordered)
        if dropped <= 0:
            return ordered, None
        return ordered, _descriptor(
            ordered,
            dropped=dropped,
            total=self._seen,
            first_retained_index=retained[0][0],
            pinned_outside=pinned_outside,
        )

    def _retain(self) -> tuple[list[tuple[int, dict[str, Any]]], list[tuple[int, dict[str, Any]]]]:
        """Keep the newest pinned decisions, then fill the budget from newest unpinned.

        Returns the retained ``(index, record)`` list (ascending stream order)
        and the retained pinned events that sit OUTSIDE the pure newest-N suffix
        (the ones whose retention displaced a newer event).
        """
        cap = self._max_events
        pinned = list(self._pinned.values())  # ascending stream order
        if len(pinned) >= cap:
            # Pinned decisions alone fill (or exceed) the cap: keep the newest
            # ``cap`` of them and retain no unpinned event, so a pinned event is
            # never dropped while an unpinned one is kept.
            retained = pinned[-cap:]
        else:
            budget = cap - len(pinned)
            newest_unpinned = list(self._newest_unpinned)[-budget:]
            retained = sorted([*pinned, *newest_unpinned], key=lambda item: item[0])
        # The pure newest-N suffix starts here when nothing is pinned; a retained
        # pinned event older than it is one that displaced a newer event.
        pure_suffix_start = max(0, self._seen - cap)
        pinned_outside = [(index, record) for index, record in retained if index < pure_suffix_start and record.get("event_type") in TERMINAL_DECISION_EVENT_TYPES]
        return retained, pinned_outside


def _descriptor(
    ordered: list[dict[str, Any]],
    *,
    dropped: int,
    total: int,
    first_retained_index: int,
    pinned_outside: list[tuple[int, dict[str, Any]]],
) -> dict[str, Any]:
    """Build the signed truncation descriptor for a retained event list."""
    # ``dropped > 0`` guarantees a non-empty retained list, so the first entry exists.
    first = ordered[0]
    # A clean oldest-prefix drop means the retained set is exactly the newest
    # ``total - dropped`` events, i.e. the oldest retained index equals the
    # dropped count. Anything else kept an older event while dropping a newer
    # one, which is a mixed drop and must not be labelled "oldest".
    dropped_end = DROPPED_END_OLDEST if first_retained_index == dropped else DROPPED_END_MIXED
    return {
        "dropped_end": dropped_end,
        "dropped_event_count": dropped,
        "retained_event_count": len(ordered),
        "total_event_count": total,
        "first_retained_id": first.get("id"),
        "first_retained_previous_hash": first.get("previous_hash"),
        "pinned_event_count": len(pinned_outside),
        "pinned_event_types": sorted({str(record.get("event_type")) for _, record in pinned_outside}),
    }
