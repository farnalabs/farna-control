"""The signed evidence manifest (FAR-1697).

The manifest is the CANONICAL, signed description of an export pack: which
organisation exported it, under what identity, when, which run ids it covers,
the per-file SHA-256 + size of every file in the bundle, and the result of
re-deriving the embedded audit chain. Everything the offline verifier is asked
to re-derive is named here; the signature covers the manifest whole.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

__all__ = [
    "AUDIT_EVENTS_FILE",
    "EVIDENCE_PACK_VERSION",
    "RUN_RECORD_FILE",
    "SUPPORTED_PACK_VERSIONS",
    "EvidenceFile",
    "build_manifest",
    "sha256_hex",
]

#: Schema version of both the pack envelope and the signed manifest.
EVIDENCE_PACK_VERSION = "1"

#: The pack format versions this build can verify. A pack whose signed
#: ``manifest.pack_version`` - or whose top-level envelope's ``pack_version``,
#: when the envelope declares one - is not a string in this set is refused as
#: ``unchecked`` by both the platform verifier and the standalone script, never
#: attempted against a different format's checks. The set is a single membership
#: check today but exists so a future format is a data change, not a second code
#: path. A pack from a NEWER format is therefore refused, not attempted: forward
#: compatibility is a deliberate refusal (unchecked), because a verifier that
#: lacks a format's rules would otherwise signal a false ``verified``.
SUPPORTED_PACK_VERSIONS = frozenset({EVIDENCE_PACK_VERSION})

#: The bundle file that carries the exported audit events (one canonical-JSON
#: event per line). Its digest is in the manifest's file list like any other
#: file, and the offline verifier reads the chain back out of it.
AUDIT_EVENTS_FILE = "audit-events.ndjson"

#: The bundle file that carries the run/delivery record (FAR-2814). When present
#: it is listed in ``files`` like any other bundle file; the manifest also names
#: it in ``run_record_file`` so an offline reader can locate it without probing.
RUN_RECORD_FILE = "run-record.json"


@dataclass(frozen=True)
class EvidenceFile:
    """One file covered by the manifest (digest + size, never the bytes)."""

    path: str
    sha256: str
    size: int

    def to_json(self) -> dict[str, Any]:
        return {"path": self.path, "sha256": self.sha256, "size": self.size}


def sha256_hex(data: bytes) -> str:
    """Return the lowercase hex SHA-256 of *data*."""
    return hashlib.sha256(data).hexdigest()


def build_manifest(
    *,
    organisation_id: str,
    exporter_identity: str,
    created_at: str,
    run_ids: list[str],
    files: list[EvidenceFile],
    audit_chain: dict[str, Any],
    truncation: Mapping[str, Any] | None = None,
    redaction: Mapping[str, Any] | None = None,
    exclusion_manifest: Mapping[str, Any] | None = None,
    capture_degraded: bool = False,
    capture_degraded_note: str | None = None,
) -> dict[str, Any]:
    """Assemble the manifest payload that gets signed.

    ``files`` is sorted by path and ``run_ids`` de-duplicated + sorted so the
    same logical pack always canonicalises to the same bytes.

    ``run_record_file`` is added only when the pack actually carries the run
    record (FAR-2814), so a pack without one keeps its historical manifest shape
    byte-for-byte.

    ``truncation`` is the descriptor stating what the exporter dropped and the
    anchor the retained segment is verified from (FAR-3161). It is added only
    when events were actually dropped, so an under-cap pack keeps its historical
    manifest shape byte-for-byte.

    ``redaction`` is the descriptor stating that the pack was redacted before
    signing and that its chain was recomputed over the redacted events. It is
    added only when supplied, so an unredacted pack keeps its
    historical manifest shape byte-for-byte.

    ``exclusion_manifest`` is the signed inventory of redacted and excluded
    fields for a redacted-derived pack. It is added only when supplied, so
    unredacted packs keep their historical manifest shape byte-for-byte.

    ``capture_degraded`` (OBS-07) marks a run whose scrub failed (a tombstone
    capture row is marked capture-degraded). It is added only when true, along
    with the optional ``capture_degraded_note``, so ordinary packs keep their
    historical manifest shape byte-for-byte and a degraded pack is never
    presented as complete.
    """
    manifest: dict[str, Any] = {
        "pack_version": EVIDENCE_PACK_VERSION,
        "organisation_id": organisation_id,
        "exporter_identity": exporter_identity,
        "created_at": created_at,
        "run_ids": sorted(set(run_ids)),
        "audit_events_file": AUDIT_EVENTS_FILE,
        "files": [entry.to_json() for entry in sorted(files, key=lambda entry: entry.path)],
        "audit_chain": audit_chain,
    }
    if any(entry.path == RUN_RECORD_FILE for entry in files):
        manifest["run_record_file"] = RUN_RECORD_FILE
    if truncation is not None:
        manifest["truncation"] = dict(truncation)
    if redaction is not None:
        manifest["redaction"] = dict(redaction)
    if exclusion_manifest is not None:
        manifest["exclusion_manifest"] = dict(exclusion_manifest)
    if capture_degraded:
        manifest["capture_degraded"] = True
        if capture_degraded_note is not None:
            manifest["capture_degraded_note"] = capture_degraded_note
    return manifest
