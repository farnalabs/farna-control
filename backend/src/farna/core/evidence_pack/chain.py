"""Offline re-derivation of the embedded audit chain (FAR-1697).

This is the same linkage check ``audit_logger.verify_chain`` performs against
the live DB, but run over plain event dicts decoded from the pack's
``audit-events.ndjson`` file — no session, no RLS, no chain-head row. It reuses
the ONE hash implementation (``farna.core.audit_logger.compute_event_hash``),
so it can never agree with a tampered claim by re-implementing the digest.

Two scopes exist (FAR-2903):

* ``scope="org"`` — the whole organisation chain, a gapless linked list from
  the genesis event. Any broken link is tamper evidence.
* ``scope="run"`` — a single run's events, which are a *subsequence* of the org
  chain: other events interleave, so a stored ``previous_hash`` that does not
  match the prior included event is an expected GAP, not tampering. The walk
  re-anchors on each event's recorded predecessor and records how many gaps it
  crossed. This is a linkage/integrity check over the exported event set
  (event count, head hash, gap count), NOT a per-event tamper proof: each
  event's derived hash only feeds the comparison for its immediate successor,
  so a gap severs that inheritance and a gapped run chain can leave its first
  event unlinked — a mutation to it need not change the summary. The tamper
  defence is the signed manifest's per-file SHA-256: any change to
  ``audit-events.ndjson`` changes its bytes, so the ``files`` check fails and
  the pack is invalid.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from farna.core.audit_logger.hashing import compute_event_hash

__all__ = ["CHAIN_SCOPES", "recompute_chain"]

#: Valid chain scopes. ``org`` is the whole estate; ``run`` is one run's
#: events, exported free on every tier (FAR-2903).
CHAIN_SCOPES: tuple[str, ...] = ("org", "run")


def _event_hash(event: Mapping[str, Any], previous_hash: str | None, organisation_id: str) -> str:
    """Re-derive one event's chain hash from its exported fields."""
    payload = event.get("payload_json")
    return compute_event_hash(
        str(event.get("event_type", "")),
        event.get("actor_user_id"),
        event.get("resource_type"),
        event.get("resource_id"),
        payload if isinstance(payload, dict) else {},
        event.get("request_id"),
        previous_hash,
        event.get("id"),
        organisation_id,
        str(event.get("created_at") or ""),
    )


def recompute_chain(
    events: Sequence[Mapping[str, Any]],
    organisation_id: str,
    *,
    truncated: bool = False,
    scope: str = "org",
) -> dict[str, Any]:
    """Walk *events* and re-derive the hash chain.

    Returns the chain-evidence dict embedded in (and signed with) the manifest:

    * ``valid`` — the links are intact
    * ``event_count`` — number of events walked
    * ``head_hash`` — hash of the final event (``None`` for an empty chain)
    * ``first_gap_index`` / ``first_tampered_id`` — the first broken link
    * ``truncated`` — whether the exporter capped the event set
    * ``scope`` — ``"org"`` (whole chain) or ``"run"`` (one run's subsequence)
    * ``gaps`` — interleaved-event gaps crossed in a ``run``-scoped chain
      (always ``0`` for an ``org`` chain)

    An empty sequence is a valid empty chain (``valid=True``, ``head_hash=None``)
    — mirroring ``audit_logger.verify_chain``'s degenerate handling.

    A ``run``-scoped chain is a subsequence of the org chain and MAY contain
    gaps: a mismatch against the prior included event is treated as an
    interleaved-event gap and re-anchored, never as a break. Because each
    event's derived hash only feeds the comparison for its immediate successor,
    a gap severs that inheritance — a gapped run chain is a linkage/integrity
    check over the exported events, not a per-event tamper proof, and can leave
    its first event unlinked (see the module docstring). The signed manifest's
    per-file SHA-256 is the tamper defence. Org-scoped chains keep the strict
    gapless check.
    """
    if scope == "run":
        return _recompute_run_chain(events, organisation_id, truncated=truncated)
    expected_prev: str | None = None
    for index, event in enumerate(events):
        if event.get("previous_hash") != expected_prev:
            return {
                "organisation_id": organisation_id,
                "event_count": len(events),
                "head_hash": None,
                "valid": False,
                "first_gap_index": index,
                "first_tampered_id": _as_optional_str(event.get("id")),
                "truncated": truncated,
                "scope": "org",
                "gaps": 0,
            }
        expected_prev = _event_hash(event, expected_prev, organisation_id)
    return {
        "organisation_id": organisation_id,
        "event_count": len(events),
        "head_hash": expected_prev,
        "valid": True,
        "first_gap_index": None,
        "first_tampered_id": None,
        "truncated": truncated,
        "scope": "org",
        "gaps": 0,
    }


def _recompute_run_chain(
    events: Sequence[Mapping[str, Any]],
    organisation_id: str,
    *,
    truncated: bool,
) -> dict[str, Any]:
    """Re-derive a run's event subsequence, re-anchoring across interleaved gaps."""
    expected_prev: str | None = None
    gaps = 0
    for index, event in enumerate(events):
        recorded = event.get("previous_hash")
        if index == 0:
            # Anchor the first included event at its recorded predecessor.
            previous_for_hash = recorded
        elif recorded == expected_prev:
            previous_for_hash = expected_prev
        else:
            # A different run's event sits between the two included events.
            gaps += 1
            previous_for_hash = recorded
        expected_prev = _event_hash(event, previous_for_hash, organisation_id)
    return {
        "organisation_id": organisation_id,
        "event_count": len(events),
        "head_hash": expected_prev,
        "valid": True,
        "first_gap_index": None,
        "first_tampered_id": None,
        "truncated": truncated,
        "scope": "run",
        "gaps": gaps,
    }


def _as_optional_str(value: object) -> str | None:
    if value is None:
        return None
    return str(value)
