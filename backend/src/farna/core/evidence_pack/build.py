"""Assemble — and sign — an offline-verifiable evidence pack (FAR-1697).

``build_evidence_pack`` is the export-side entry point: it writes the audit
events into the bundle as ``audit-events.ndjson``, re-derives the chain result,
builds the canonical manifest, signs it with the configured Ed25519 key, and
returns the self-contained pack (manifest + signature + published key + file
bytes). The offline verifier consumes exactly this object.
"""

from __future__ import annotations

import base64
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from farna.core.evidence_pack.canonical import encode_ndjson
from farna.core.evidence_pack.chain import recompute_chain
from farna.core.evidence_pack.manifest import (
    AUDIT_EVENTS_FILE,
    EVIDENCE_PACK_VERSION,
    EvidenceFile,
    build_manifest,
    sha256_hex,
)
from farna.core.evidence_pack.signing import (
    public_key_pem_from_private,
    resolve_signing_key_pem,
    sign_manifest,
)
from farna.settings import get_settings

__all__ = ["build_evidence_pack"]


def _exporter_identity(override: str | None) -> str:
    """Resolve the stamped exporter identity (never a credential)."""
    if override is not None:
        return override
    configured = get_settings().evidence_exporter_identity
    return configured or "farna-control"


def build_evidence_pack(
    *,
    organisation_id: str,
    events: Sequence[Mapping[str, Any]],
    extra_files: Mapping[str, bytes] | None = None,
    run_ids: Sequence[str] = (),
    exporter_identity: str | None = None,
    created_at: str | None = None,
    private_key_pem: str | None = None,
    truncated: bool = False,
    truncation: Mapping[str, Any] | None = None,
    redaction: Mapping[str, Any] | None = None,
    exclusion_manifest: Mapping[str, Any] | None = None,
    capture_degraded: bool = False,
    capture_degraded_note: str | None = None,
    scope: str = "org",
) -> dict[str, Any]:
    """Build and sign an evidence pack over *events*.

    ``events`` are audit-event dicts (the shape ``audit_logger`` exports: id,
    event_type, actor_user_id, resource_type, resource_id, payload_json,
    request_id, previous_hash, created_at). ``extra_files`` are additional
    bundle files (path -> bytes); their digests join the manifest's file list.
    The signing key resolves from ``private_key_pem``, then
    ``FARNA_CONTROL_EVIDENCE_SIGNING_KEY``, then the file named by
    ``FARNA_CONTROL_EVIDENCE_SIGNING_KEY_FILE`` (the launcher mints that file on
    first boot), and signing fails closed when none is available.

    ``scope`` selects the chain derivation: ``"org"`` (default) requires the
    events to be the gapless whole-org chain; ``"run"`` treats them as a single
    run's subsequence and re-anchors across interleaved events (FAR-2903).

    ``truncation`` is the descriptor stating what the exporter dropped and the
    anchor the retained segment is verified from (FAR-3161). It is embedded in
    the signed manifest only when supplied, and only a truncated pack may carry
    one: a descriptor without ``truncated=True`` (or the reverse) is a
    programming error and fails loud rather than signing an inconsistent claim.

    ``redaction`` is the descriptor stating the pack was redacted before signing
    and its chain recomputed over the redacted events. It is embedded
    in the signed manifest only when supplied, so an unredacted pack keeps its
    historical manifest bytes. The caller redacts ``events``/``extra_files``
    BEFORE calling this function; the chain is derived from those redacted
    events, which is why the offline verifier re-derives the same result.

    ``capture_degraded`` marks a pack whose run had a failed scrub/tombstone
    capture row (OBS-07). The signed manifest records the marker and optional
    note so no reader presents the record as complete.
    """
    if (truncation is not None) != truncated:
        raise ValueError("truncated and truncation must be set together: a descriptor without truncation (or truncation without a descriptor) is an inconsistent pack")
    resolved_key = resolve_signing_key_pem(private_key_pem)
    resolved_created_at = created_at or datetime.now(UTC).isoformat()

    payloads: dict[str, bytes] = {AUDIT_EVENTS_FILE: encode_ndjson(events)}
    for path, content in (extra_files or {}).items():
        if path in payloads:
            raise ValueError(f"duplicate bundle file path: {path!r}")
        if not isinstance(content, bytes):
            raise TypeError(f"bundle file {path!r} content must be bytes, got {type(content).__name__}")
        payloads[path] = content

    file_entries = [EvidenceFile(path=path, sha256=sha256_hex(content), size=len(content)) for path, content in payloads.items()]
    audit_chain = recompute_chain(events, organisation_id, truncated=truncated, scope=scope)
    manifest = build_manifest(
        organisation_id=organisation_id,
        exporter_identity=_exporter_identity(exporter_identity),
        created_at=resolved_created_at,
        run_ids=list(run_ids),
        files=file_entries,
        audit_chain=audit_chain,
        truncation=truncation,
        redaction=redaction,
        exclusion_manifest=exclusion_manifest,
        capture_degraded=capture_degraded,
        capture_degraded_note=capture_degraded_note,
    )
    signature = sign_manifest(manifest, resolved_key)
    return {
        "pack_version": EVIDENCE_PACK_VERSION,
        "manifest": manifest,
        "signature": signature,
        "verification_key": {
            "algorithm": "ed25519",
            "public_key_pem": public_key_pem_from_private(resolved_key),
        },
        "files": {path: {"content_b64": base64.b64encode(content).decode("ascii")} for path, content in payloads.items()},
    }
