"""Snapshot-level identity and provenance for the immutable run binding snapshot (SNAP-05).

A rendered binding-snapshot payload carries a snapshot-level identity alongside
its ordered slot records: the owning run id and mint timestamp read from the
immutable ``run_binding_snapshots`` rows, a derived canonical content digest,
and per-field provenance for those identity facts. The same payload is rendered
on the run record API, in the first-run receipt and inside the signed evidence
pack's ``run-record.json``, so the receipt and the signed artefact identify the
exact minted snapshot and match the run record.

The digest is recomputed over the FINAL rendered slot bytes whenever the payload
is sealed (after the config mask, and again after evidence redaction). A
published surface therefore never hashes a raw credential-bearing value, and an
auditor can recompute the built-in digest from the signed run record alone.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from typing import Any

__all__ = [
    "REASON_MINTED_AT_UNAVAILABLE",
    "REASON_RUN_ID_UNAVAILABLE",
    "SNAPSHOT_DIGEST_METHOD",
    "SNAPSHOT_IDENTITY_FIELDS",
    "compute_binding_snapshot_digest",
    "seal_binding_snapshot_payload",
    "snapshot_identity_provenance",
]

SNAPSHOT_IDENTITY_FIELDS: tuple[str, ...] = ("run_id", "minted_at", "snapshot_digest")
SNAPSHOT_DIGEST_METHOD = "binding_snapshot.canonical_digest"
REASON_RUN_ID_UNAVAILABLE = "The binding snapshot was not read from an immutable run_binding_snapshots row."
REASON_MINTED_AT_UNAVAILABLE = "The binding snapshot mint timestamp was not read from an immutable run_binding_snapshots row."

_PROVENANCE_OBSERVED = "observed"
_PROVENANCE_DERIVED = "derived"
_PROVENANCE_UNAVAILABLE = "unavailable"


def compute_binding_snapshot_digest(payload: Mapping[str, Any]) -> str:
    """Derive the snapshot identity digest from a rendered snapshot payload.

    The digest covers the snapshot schema version, the row-sourced identity
    fields and the ordered slot records (never the digest or provenance fields
    themselves), so any change to the snapshot content changes its identity and
    an offline auditor can recompute the value from the signed record.
    """
    raw_identity = payload.get("snapshot_identity")
    identity = raw_identity if isinstance(raw_identity, Mapping) else {}
    raw_slots = payload.get("slots")
    slots = list(raw_slots) if isinstance(raw_slots, list) else []
    content = {
        "schema_version": payload.get("schema_version"),
        "run_id": identity.get("run_id"),
        "minted_at": identity.get("minted_at"),
        "slots": slots,
    }
    # Same canonical JSON form as the evidence-pack manifest encoder (sorted
    # keys, compact separators, literal UTF-8), inlined here so this leaf module
    # does not pull in the evidence-pack package (which imports the binding
    # snapshot package and would form a cycle).
    encoded = json.dumps(content, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def snapshot_identity_provenance(identity: Mapping[str, Any]) -> dict[str, dict[str, str]]:
    """Return the per-field provenance map for the snapshot identity fields."""
    return {
        "run_id": _observed_or_unavailable(identity.get("run_id"), REASON_RUN_ID_UNAVAILABLE),
        "minted_at": _observed_or_unavailable(identity.get("minted_at"), REASON_MINTED_AT_UNAVAILABLE),
        "snapshot_digest": {"provenance_class": _PROVENANCE_DERIVED, "method": SNAPSHOT_DIGEST_METHOD},
    }


def seal_binding_snapshot_payload(payload: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Return a copy of *payload* with its identity digest and provenance sealed.

    Re-sealing computes the digest over the payload's current slot records, so
    after masking or evidence redaction the published digest matches the bytes
    in the record and no raw credential-bearing value is hashed for a rendered
    surface.
    """
    if payload is None:
        return None
    sealed = dict(payload)
    raw_identity = sealed.get("snapshot_identity")
    identity: dict[str, Any] = dict(raw_identity) if isinstance(raw_identity, Mapping) else {}
    sealed["snapshot_identity"] = identity
    identity["snapshot_digest"] = compute_binding_snapshot_digest(sealed)
    sealed["snapshot_identity_provenance"] = snapshot_identity_provenance(identity)
    return sealed


def _observed_or_unavailable(value: Any, reason: str) -> dict[str, str]:
    if isinstance(value, str) and value.strip():
        return {"provenance_class": _PROVENANCE_OBSERVED}
    return {"provenance_class": _PROVENANCE_UNAVAILABLE, "reason": reason}
