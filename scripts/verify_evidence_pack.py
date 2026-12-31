#!/usr/bin/env python3
"""Standalone offline verifier for a Farna Control evidence pack (FAR-3214).

This file is deliberately self-contained and dependency-light: it runs with only
Python 3.12 (or newer) and the ``cryptography`` package. It does **not** import
``farna`` or any other package the platform installs, so an outside auditor can
copy this one file next to a pack and a pre-published public key and verify it
without installing Farna Control at all.

It implements exactly the checks and the outcome/exit-code contract of
``farna-control evidence verify``:

* **Authorship** - the Ed25519 signature over the canonical manifest bytes
  verifies under the supplied public key, and the signature's ``key_id`` is that
  key's fingerprint (SHA-256 of the DER SubjectPublicKeyInfo, first 16 hex
  characters).
* **Files** - every file listed in the signed manifest is base64-decoded, its
  SHA-256 and size are recomputed and compared against the signed values, and an
  unlisted file in the bundle is a contradiction.
* **Audit chain** - ``audit-events.ndjson`` is decoded and the chain is re-derived
  with the one audit-event hash, then compared field-by-field against the signed
  ``audit_chain`` summary (including the ``scope`` and interleaved-gap handling).
* **Truncation descriptor** - a truncated chain must carry a consistent, signed
  truncation descriptor, and that descriptor must agree with the events file.
* **Exclusion manifest** - when the signed manifest carries an exclusion
  manifest, its redacted fields must match the fields actually redacted in the
  artefacts (and no redaction-vocabulary field may be left unredacted), it must
  enumerate the canonical run-record excluded-field inventory, every declared
  excluded field must be absent from the top level of ``run-record.json`` (and
  the never-exported data fields absent from every audit-event payload and from
  the run record outside its ``binding_snapshot`` user-config subtree at any
  depth), and
  its event count must agree with the redacted events. A non-string item in
  either list is a manifest shape error (``unchecked``), never a crash.
* **Embedded key** - the artefact's embedded verification key, when usable, must
  fingerprint-match the supplied key.
* **Format version** - the signed manifest's ``pack_version`` (and the pack
  envelope's ``pack_version``, when the envelope declares one) must be a string
  in the set of formats this build can verify (currently ``1``). A non-string
  value or an unsupported version is refused, never coerced or attempted.

Only ``verified`` is a positive verdict. An input the verifier cannot check (an
unknown key id, malformed/oversize input, an unusable key, an unsupported or
non-string pack format version on a signed pack) reads ``unchecked``; an artefact
with no signature value (no signature block, or a ``value`` that is not a
non-empty string) reads ``unsigned`` (even when its format version is
unsupported, because the signature-value check runs first); and an intact
artefact whose own signed audit chain does not declare the evidence verified
reads ``outcome_not_verified``. The verifier never raises on hostile input.

Exit codes match the CLI:

* ``0`` - verified
* ``1`` - tampered (a value contradicts the signed artefact)
* ``2`` - unchecked (verification could not be completed on this input, including
  an unsupported or non-string pack format version)
* ``3`` - unsigned (the artefact carries no signature)
* ``4`` - outcome not verified (intact, but its signed outcome is not verified)
* ``5`` - self-check failed: a supplied comparison did not match, the
  ``--checksums`` file could not be read (or exceeds the read ceiling), that
  file has no entry for this verifier, or the verifier's own file could not be
  read (so no digest could be computed)
* ``6`` - self-check reported its facts and compared nothing (neither
  ``--expect-digest`` nor ``--checksums`` was supplied)
* ``7`` - self-check could not complete: an unexpected error stopped it finishing
  (for example a broken output pipe or an out-of-memory failure)

``argparse`` also exits ``2`` for a usage error, which is raised before any
verification runs. A self-check run never exits ``1`` (that code means a tampered
pack, which a self-check never inspects), and it exits ``0`` only when a supplied
comparison matched. The self-check dispatch catches any unexpected exception at
the ``main`` boundary and reports it as ``7``, so it can never escape as a
traceback (which would surface as ``1``).

Honest boundary: this proves authorship, per-file integrity and re-derivation of
the embedded chain against the signed summary. It does **not** prove that the
chain shows no events were omitted, nor that the recorded facts are true.

The verifier also carries a **self-check** surface (``--self-check``) that
reports, as facts only, its own version, the evidence-pack formats this build
enforces (the supported set), the path of the file it is running from, and that
file's SHA-256, plus the exact by-hand command to reproduce the digest. The reported
path and commands are written as exact UTF-8 bytes straight to the output
stream's buffer, so a path containing a non-ASCII character is reproduced
exactly whatever codec the console uses; a stream with no buffer is written only
when its own codec can represent the text, and a failure there surfaces as exit
``7`` rather than a substituted character. That version is
the verifier's own independent semantic version (``TOOL_VERSION``): it is bumped
when this file's behaviour changes and is deliberately **not** coupled to the
product release, because ``scripts/bump-version.py`` never rewrites this
standalone script - a product version bump must never fail this file's tests or
block a release. It never claims its own integrity is good: a replaced binary
would print its own reassurance, so the command states facts and instructions
only. A supplied digest comparison (``--expect-digest`` or ``--checksums``) is
the only pass/fail path, and the value it is checked against must be obtained
independently of the artefact. A bare ``--self-check`` compares nothing and exits
``6``, so `facts printed` can never be read as `verified`. The self-check catches
corruption and a swapped file; it does **not** prove an uncompromised build - the
stronger anchors are the signed release manifest, build provenance, and reading
this script itself.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import hashlib
import json
import os
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TextIO

from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

#: The outcome vocabulary, mirroring the platform verifier. ``verified`` is the
#: ONLY positive verdict.
_LIT_0 = ""
_LIT_1 = "'"
_LIT_2 = ", "
_LIT_3 = "\n"
_LIT_4 = "audit_chain"
_LIT_5 = "audit_events_file"
_LIT_6 = "created_at"
_LIT_7 = "dropped_end"
_LIT_8 = "event_count"
_LIT_9 = "excluded_fields"
_LIT_10 = "exclusion_manifest"
_LIT_11 = "exporter_identity"
_LIT_12 = "files"
_LIT_13 = "first_gap_index"
_LIT_14 = "first_retained_id"
_LIT_15 = "first_retained_previous_hash"
_LIT_16 = "first_tampered_id"
_LIT_17 = "gaps"
_LIT_18 = "head_hash"
_LIT_19 = "id"
_LIT_20 = "note"
_LIT_21 = "org"
_LIT_22 = "organisation_id"
_LIT_23 = "pack_version"
_LIT_24 = "path"
_LIT_25 = "payload_json"
_LIT_26 = "previous_hash"
_LIT_27 = "redacted_event_count"
_LIT_28 = "redacted_fields"
_LIT_29 = "redaction"
_LIT_30 = "retained_event_count"
_LIT_31 = "scope"
_LIT_32 = "size"
_LIT_33 = "truncated"
_LIT_34 = "utf-8"
_LIT_35 = "valid"
_LIT_36 = "value"
_LIT_37 = "capture_degraded"
_LIT_38 = "capture_degraded_note"
_LIT_39 = "degraded_note"
OUTCOME_VERIFIED = "verified"
OUTCOME_TAMPERED = "tampered"
OUTCOME_UNCHECKED = "unchecked"
OUTCOME_UNSIGNED = "unsigned"
OUTCOME_NOT_VERIFIED = "outcome_not_verified"
EXCLUSION_MANIFEST_NOTE = "This pack is derived from redacted artefacts; completeness is limited to the signed exclusion manifest."
_CAPTURE_DEGRADED_FALLBACK_NOTE = "the run record is capture-degraded and is not complete"
_REDACTED_SENTINEL = "[REDACTED]"

#: Mirror of ``farna.core.redaction_vocabulary`` (this file must not import farna).
REDACTION_CLASS_FIELDS: dict[str, frozenset[str]] = {
    "sensitive_output": frozenset(
        {
            "raw_output",
            "raw",
            "model_response",
            "response_text",
            "reasoning",
            "judge_output",
            "match_groups",
            "matched_text",
            "output_text",
            "chain_of_thought",
            "prompt",
            "tool_args",
        }
    ),
    "internal_metadata": frozenset(
        {
            "config",
            "check_config",
            "node_id",
            "snapshot_id",
            "snapshot",
            "pipeline_internals",
        }
    ),
}
PACK_STRUCTURAL_REDACTED_KEYS: frozenset[str] = frozenset({"actor_display_name", "error_detail", "delivered_pr_urls"})
_REDACTED_FIELD_VOCABULARY: frozenset[str] = frozenset({_LIT_11}) | PACK_STRUCTURAL_REDACTED_KEYS | frozenset().union(*REDACTION_CLASS_FIELDS.values())
#: Mirror of ``farna.core.redaction_vocabulary.PACK_EXCLUDED_FIELDS``: the
#: run-record fields the exporter deliberately omits from a signed pack. The
#: verifier requires the signed exclusion manifest to enumerate every one of
#: them and checks each declared excluded field is absent from the top level of
#: run-record.json.
#: Mirror of ``PACK_NEVER_EXPORTED_FIELDS``: legacy raw-output/telemetry and
#: derived run-IO fields that must be absent from every audit-event payload and
#: from the run record outside its ``binding_snapshot`` user-config subtree, at
#: any depth.
PACK_NEVER_EXPORTED_FIELDS: frozenset[str] = frozenset(
    {
        "outputs_json",
        "node_telemetry_json",
        "raw_output_markers",
        "node_telemetry",
        "fixture_map",
        "node_labels",
        "stdout_total_length",
        "stderr_total_length",
    }
)
PACK_EXCLUDED_FIELDS: frozenset[str] = frozenset(
    {
        "account_id",
        "admission_deferred_at",
        "batch_id",
        "blocked_partial_summary",
        "cancel_reason",
        "cancellation_requested",
        "cancelled_by",
        "claim_count",
        "claim_token",
        "claimed_by",
        "cost_breakdown",
        "dispatch_phase",
        "dispatch_phase_entered_at",
        "dispatch_phase_history",
        "dispatch_phase_write_drops",
        "dispatched_at",
        "dispatcher",
        "enqueue_failed_at",
        "execution_attempt_count",
        "fixture_map",
        "guardrail_override_resume_pending",
        "guardrail_summary_json",
        "heartbeat_at",
        "idempotency_key",
        "input_hash",
        "input_payload",
        "is_replay",
        "langgraph_thread_id",
        "ledger_refused_at",
        "ledger_written",
        "node_attempt_count",
        "node_deadline_watchdog_fired_count",
        "node_labels",
        "node_telemetry",
        "node_telemetry_json",
        "node_token_usage",
        "outputs_json",
        "owner_unresolved",
        "parent_run_id",
        "rate_limit_key",
        "raw_output_markers",
        "run_group_id",
        "run_group_kind",
        "sandbox_dispatch_state",
        "sandbox_id",
        "saq_job_id",
        "schema_validation_outcome",
        "schema_validator_mode",
        "seam_coverage_json",
        "stderr_total_length",
        "stdout_total_length",
        "trigger_id",
        "updated_at",
        "variant_config_snapshot",
        "variant_group_id",
        "work_item_id",
        "work_item_refs",
        "workspace_inputs_drift_detected",
    }
)

#: Exit codes for the outcome vocabulary, identical to the CLI.
EXIT_VERIFIED = 0
EXIT_TAMPERED = 1
EXIT_UNCHECKED = 2
EXIT_UNSIGNED = 3
EXIT_NOT_VERIFIED = 4

#: Exit code for a self-check that failed (a ``--expect-digest`` or
#: ``--checksums`` mismatch, an unreadable or oversized checksum file, a checksum
#: file with no entry for this verifier, or the verifier's own file being
#: unreadable so no digest could be computed). Deliberately distinct from the
#: pack-verdict codes 0-4 so it can never be read as ``VALID`` or as a tampered
#: pack, and it is never ``0`` so a pipeline that pins the tool cannot pass on a
#: mismatch.
EXIT_SELF_CHECK_FAILED = 5

#: Exit code for a ``--self-check`` run that reported its facts and compared
#: nothing (neither ``--expect-digest`` nor ``--checksums`` was supplied).
#: Distinct from ``0`` because ``0`` means "a supplied comparison matched", and a
#: pipeline must never read `facts printed` as `verified`.
EXIT_SELF_CHECK_NO_COMPARISON = 6

#: Exit code for a ``--self-check`` run that could not complete because an
#: unexpected error stopped it finishing (a broken output pipe, an out-of-memory
#: failure, and so on). Distinct from the pack-verdict codes 0-4 - in particular
#: never ``1``, which means a tampered pack - so a boundary failure can never be
#: misread as a verdict about a pack the self-check never inspects.
EXIT_SELF_CHECK_INCOMPLETE = 7

#: This verifier's own semantic version (``MAJOR.MINOR.PATCH``). It is independent
#: of the product release on purpose: the verifier ships as a standalone file an
#: auditor copies next to a pack, so its version tracks changes to *this
#: verifier's own behaviour* - not the platform's release cadence. Bump it here
#: whenever the checks or the printed facts change. It is deliberately NOT written
#: by ``scripts/bump-version.py`` and NOT tied to ``backend/pyproject.toml``: a
#: product version bump must never turn this file's tests red and block a release.
TOOL_VERSION = "1.2.0"

#: The evidence-pack format this verifier's checks are written against
#: (``manifest.pack_version``). ``--self-check`` renders the sorted
#: :data:`SUPPORTED_PACK_VERSIONS` set as a fact about this build, and that set is
#: ENFORCED: a pack whose ``manifest.pack_version`` - or whose top-level
#: envelope's ``pack_version``, when the envelope declares one - is not a string
#: in :data:`SUPPORTED_PACK_VERSIONS` is refused as ``unchecked`` (exit 2), never
#: attempted against this format's checks. A parity test pins it to
#: ``farna.core.evidence_pack.manifest.EVIDENCE_PACK_VERSION`` so the two can never
#: drift apart silently.
PACK_FORMAT = "1"

#: The pack format versions this build can verify. A pack whose signed
#: ``manifest.pack_version`` (or whose present top-level envelope
#: ``pack_version``) is not a string in this set reads ``unchecked``; a
#: non-string value (integer, list, null, bool) is a contradiction refused rather
#: than coerced to its string form. A pack from a NEWER format is refused, not
#: attempted: forward compatibility is a deliberate refusal, because a verifier
#: that lacks a format's rules would otherwise risk a false ``verified``.
SUPPORTED_PACK_VERSIONS = frozenset({PACK_FORMAT})

#: Ceiling on the checksum file the self-check will read, so a pathologically
#: large ``--checksums`` input fails fast as ``5`` rather than exhausting memory.
_MAX_CHECKSUMS_BYTES = 4 * 1024 * 1024

#: The optional algorithm prefix on a supplied digest (as printed by ``sha256sum``
#: in certain modes and by some checksum manifests). It is normalised away before
#: comparison, case-insensitively. One definition so the printed label, the
#: accepted-prefix check and the prefix length can never drift apart.
_SHA256_PREFIX = "sha256:"

#: Placeholder path used by the ``--help`` by-hand reproduction commands. It is
#: single-quoted per shell so the printed command is runnable as printed.
_QUOTED_FILE_PLACEHOLDER = "'<file>'"

#: Defensive ceiling on a single bundle file, and the equivalent base64 length.
_MAX_FILE_BYTES = 512 * 1024 * 1024
_MAX_BASE64_CHARS = (4 * _MAX_FILE_BYTES // 3) + 4

_CHAIN_FIELDS = (
    _LIT_22,
    _LIT_8,
    _LIT_18,
    _LIT_35,
    _LIT_13,
    _LIT_16,
    _LIT_33,
    _LIT_31,
    _LIT_17,
)

_TRUNCATION_REQUIRED_FIELDS = (
    _LIT_7,
    "dropped_event_count",
    _LIT_30,
    "total_event_count",
    _LIT_14,
    _LIT_15,
    "pinned_event_count",
)

_DROPPED_END_OLDEST = "oldest"
_DROPPED_END_MIXED = "mixed"
_DROPPED_END_VALUES = frozenset({_DROPPED_END_OLDEST, _DROPPED_END_MIXED})


# ---------------------------------------------------------------------------
# Canonical serialisation (must match the exporter byte-for-byte)
# ---------------------------------------------------------------------------


def canonical_json_bytes(payload: Mapping[str, Any]) -> bytes:
    """Serialise *payload* to the canonical bytes covered by the signature."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(_LIT_34)


def decode_ndjson(data: bytes) -> list[dict[str, Any]]:
    """Decode newline-delimited JSON into a list of objects.

    Blank lines are ignored. Raises :class:`ValueError` if a line is not a JSON
    object, so a malformed events file fails the chain re-derivation loudly
    rather than silently shortening the chain.
    """
    text = data.decode(_LIT_34)
    records: list[dict[str, Any]] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            parsed = json.loads(line)
        except (ValueError, RecursionError) as exc:
            raise ValueError(f"audit-events file contains a non-JSON line: {exc}") from exc
        if not isinstance(parsed, dict):
            raise ValueError("audit-events file contains a non-object record")
        records.append(parsed)
    return records


def sha256_hex(data: bytes) -> str:
    """Return the lowercase hex SHA-256 of *data*."""
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------------------
# The one audit-event hash + chain re-derivation (must match the platform)
# ---------------------------------------------------------------------------


def _uuid_or_none(value: object) -> str | None:
    if value is None:
        return None
    return str(value)


def compute_event_hash(
    event_type: str,
    actor_user_id: object,
    resource_type: str | None,
    resource_id: object,
    payload_json: dict[str, Any],
    request_id: str | None,
    previous_hash: str | None,
    event_id: object,
    organisation_id: object,
    created_at: str,
) -> str:
    """Compute the SHA-256 hash of the canonical audit-event JSON."""
    canonical = json.dumps(
        {
            "event_type": event_type,
            "actor_user_id": _uuid_or_none(actor_user_id),
            "resource_type": resource_type,
            "resource_id": _uuid_or_none(resource_id),
            _LIT_25: payload_json,
            "request_id": request_id,
            _LIT_26: previous_hash,
            "event_id": _uuid_or_none(event_id),
            _LIT_22: _uuid_or_none(organisation_id),
            _LIT_6: created_at,
        },
        separators=(",", ":"),
        sort_keys=True,
        default=str,
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def _event_hash(event: Mapping[str, Any], previous_hash: str | None, organisation_id: str) -> str:
    payload = event.get(_LIT_25)
    return compute_event_hash(
        str(event.get("event_type", _LIT_0)),
        event.get("actor_user_id"),
        event.get("resource_type"),
        event.get("resource_id"),
        payload if isinstance(payload, dict) else {},
        event.get("request_id"),
        previous_hash,
        event.get(_LIT_19),
        organisation_id,
        str(event.get(_LIT_6) or _LIT_0),
    )


def _as_optional_str(value: object) -> str | None:
    if value is None:
        return None
    return str(value)


def _recompute_run_chain(events: Sequence[Mapping[str, Any]], organisation_id: str, *, truncated: bool) -> dict[str, Any]:
    expected_prev: str | None = None
    gaps = 0
    for index, event in enumerate(events):
        recorded = event.get(_LIT_26)
        if index == 0:
            previous_for_hash = recorded
        elif recorded == expected_prev:
            previous_for_hash = expected_prev
        else:
            gaps += 1
            previous_for_hash = recorded
        expected_prev = _event_hash(event, previous_for_hash, organisation_id)
    return {
        _LIT_22: organisation_id,
        _LIT_8: len(events),
        _LIT_18: expected_prev,
        _LIT_35: True,
        _LIT_13: None,
        _LIT_16: None,
        _LIT_33: truncated,
        _LIT_31: "run",
        _LIT_17: gaps,
    }


def recompute_chain(events: Sequence[Mapping[str, Any]], organisation_id: str, *, truncated: bool = False, scope: str = _LIT_21) -> dict[str, Any]:
    """Walk *events* and re-derive the hash chain (org and run scopes)."""
    if scope == "run":
        return _recompute_run_chain(events, organisation_id, truncated=truncated)
    expected_prev: str | None = None
    for index, event in enumerate(events):
        if event.get(_LIT_26) != expected_prev:
            return {
                _LIT_22: organisation_id,
                _LIT_8: len(events),
                _LIT_18: None,
                _LIT_35: False,
                _LIT_13: index,
                _LIT_16: _as_optional_str(event.get(_LIT_19)),
                _LIT_33: truncated,
                _LIT_31: _LIT_21,
                _LIT_17: 0,
            }
        expected_prev = _event_hash(event, expected_prev, organisation_id)
    return {
        _LIT_22: organisation_id,
        _LIT_8: len(events),
        _LIT_18: expected_prev,
        _LIT_35: True,
        _LIT_13: None,
        _LIT_16: None,
        _LIT_33: truncated,
        _LIT_31: _LIT_21,
        _LIT_17: 0,
    }


# ---------------------------------------------------------------------------
# Ed25519 helpers (re-implemented on ``cryptography`` only)
# ---------------------------------------------------------------------------


def _load_ed25519_public_key(public_key_pem: str) -> Ed25519PublicKey | None:
    """Load an Ed25519 public key from *public_key_pem*, or ``None`` if unusable."""
    try:
        key = serialization.load_pem_public_key(public_key_pem.encode())
    except (TypeError, ValueError, UnsupportedAlgorithm):
        return None
    if not isinstance(key, Ed25519PublicKey):
        return None
    return key


def key_fingerprint(public_key_pem: str) -> str:
    """SHA-256 over the DER SubjectPublicKeyInfo, first 16 hex characters."""
    der = serialization.load_pem_public_key(public_key_pem.encode()).public_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return hashlib.sha256(der).hexdigest()[:16]


def _usable_key_fingerprint(public_key_pem: str) -> str | None:
    """The fingerprint of a usable PEM public key, or ``None`` if it is unusable."""
    try:
        return key_fingerprint(public_key_pem)
    except (TypeError, ValueError, UnsupportedAlgorithm):
        return None


def _verify_signature(public_key_pem: str, data: bytes, signature: str) -> bool:
    """Verify an Ed25519 signature (base64, non-validating decode) over *data*."""
    try:
        sig_bytes = base64.b64decode(signature)
    except (TypeError, ValueError):
        return False
    key = _load_ed25519_public_key(public_key_pem)
    if key is None:
        return False
    try:
        key.verify(sig_bytes, data)
    except (InvalidSignature, TypeError, ValueError, UnsupportedAlgorithm):
        return False
    return True


# ---------------------------------------------------------------------------
# Result type
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class OfflineVerificationResult:
    """The outcome of an offline verification, broken out by check."""

    valid: bool
    manifest_ok: bool
    authorship_ok: bool
    files_ok: bool
    chain_ok: bool
    errors: tuple[str, ...]
    outcome: str
    redaction: Mapping[str, Any] | None = None
    exclusion_manifest: Mapping[str, Any] | None = None
    # OBS-07: the signed manifest's capture-degraded marker, surfaced after
    # authorship verifies. ``None`` on a clean pack (or an old pack without
    # the field) so the serialized result stays byte-identical for it.
    capture_degraded: bool | None = None
    capture_degraded_note: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload = {
            _LIT_35: self.valid,
            "outcome": self.outcome,
            "manifest_ok": self.manifest_ok,
            "authorship_ok": self.authorship_ok,
            "files_ok": self.files_ok,
            "chain_ok": self.chain_ok,
            "errors": list(self.errors),
        }
        if self.redaction is not None:
            payload[_LIT_29] = self.redaction
        if self.exclusion_manifest is not None:
            payload[_LIT_10] = self.exclusion_manifest
        if self.capture_degraded is not None:
            payload[_LIT_37] = self.capture_degraded
        if self.capture_degraded_note is not None:
            payload[_LIT_38] = self.capture_degraded_note
        return payload


@dataclass(frozen=True)
class _CheckOutcome:
    """A check's result, split into 'passed', 'contradiction' and 'could not check'."""

    ok: bool
    tampered: bool
    unavailable: bool


# ---------------------------------------------------------------------------
# Verification
# ---------------------------------------------------------------------------


_NESTING_UNCHECKED_ERROR = "verification could not be completed: the artefact nesting exceeds the supported depth"


def verify_evidence_pack(pack: Mapping[str, Any], *, public_key_pem: str) -> OfflineVerificationResult:
    """Verify *pack* against the pre-published *public_key_pem*. Never raises.

    A pathologically nested artefact that exhausts the recursive walkers reads
    ``unchecked``, never a traceback.
    """
    try:
        return _verify_evidence_pack(pack, public_key_pem=public_key_pem)
    except RecursionError:
        return OfflineVerificationResult(
            valid=False,
            manifest_ok=False,
            authorship_ok=False,
            files_ok=False,
            chain_ok=False,
            errors=(_NESTING_UNCHECKED_ERROR,),
            outcome=OUTCOME_UNCHECKED,
        )


def _verify_evidence_pack(pack: Mapping[str, Any], *, public_key_pem: str) -> OfflineVerificationResult:
    """The verification body; :func:`verify_evidence_pack` adds the crash guard."""
    errors: list[str] = []

    if not isinstance(pack, Mapping):
        return OfflineVerificationResult(
            valid=False,
            manifest_ok=False,
            authorship_ok=False,
            files_ok=False,
            chain_ok=False,
            errors=(f"the evidence pack must be a mapping, not {type(pack).__name__}",),
            outcome=OUTCOME_UNCHECKED,
        )

    manifest = pack.get("manifest")
    signature = pack.get("signature")
    files = pack.get(_LIT_12)
    if not isinstance(manifest, Mapping) or not isinstance(signature, Mapping) or not isinstance(files, Mapping):
        outcome = OUTCOME_UNCHECKED if _has_signature_value(pack) else OUTCOME_UNSIGNED
        return OfflineVerificationResult(
            valid=False,
            manifest_ok=False,
            authorship_ok=False,
            files_ok=False,
            chain_ok=False,
            errors=("pack is missing a manifest, signature or files section",),
            outcome=outcome,
        )

    manifest_errors = _validate_manifest(manifest)
    errors.extend(manifest_errors)
    manifest_ok = not manifest_errors
    envelope_version_errors = _envelope_pack_version_errors(pack, manifest)
    errors.extend(envelope_version_errors)
    envelope_version_ok = not envelope_version_errors

    authorship_ok = check_authorship(manifest, signature, public_key_pem, errors)
    files_check = _check_files(manifest, files, errors)
    chain_check = _check_chain(manifest, files, errors)
    exclusion_check = _check_exclusion_manifest(manifest, files, errors)
    check_embedded_key(pack, public_key_pem, errors)

    outcome = _classify_outcome(
        pack,
        signature=signature,
        manifest=manifest,
        files=files,
        public_key_pem=public_key_pem,
        manifest_ok=manifest_ok,
        envelope_version_ok=envelope_version_ok,
        authorship_ok=authorship_ok,
        files_check=files_check,
        chain_check=chain_check,
        exclusion_check=exclusion_check,
        errors=errors,
    )
    return OfflineVerificationResult(
        valid=outcome == OUTCOME_VERIFIED,
        manifest_ok=manifest_ok,
        authorship_ok=authorship_ok,
        files_ok=files_check.ok,
        chain_ok=chain_check.ok,
        errors=tuple(errors),
        outcome=outcome,
        redaction=dict(manifest[_LIT_29]) if authorship_ok and isinstance(manifest.get(_LIT_29), Mapping) else None,
        exclusion_manifest=dict(manifest[_LIT_10]) if authorship_ok and isinstance(manifest.get(_LIT_10), Mapping) else None,
        capture_degraded=_capture_degraded_descriptor(manifest) if authorship_ok else None,
        capture_degraded_note=_capture_degraded_note(manifest) if authorship_ok else None,
    )


def _capture_degraded_descriptor(manifest: Mapping[str, Any]) -> bool | None:
    """The signed capture-degraded marker, surfaced after authorship verifies."""
    value = manifest.get(_LIT_37)
    return value if isinstance(value, bool) else None


def _capture_degraded_note(manifest: Mapping[str, Any]) -> str | None:
    """The signed degraded note, surfaced after authorship verifies."""
    value = manifest.get(_LIT_38)
    return value if isinstance(value, str) and value else None


def _classify_outcome(
    pack: Mapping[str, Any],
    *,
    signature: Mapping[str, Any],
    manifest: Mapping[str, Any],
    files: Mapping[str, Any],
    public_key_pem: str,
    manifest_ok: bool,
    envelope_version_ok: bool,
    authorship_ok: bool,
    files_check: _CheckOutcome,
    chain_check: _CheckOutcome,
    exclusion_check: _CheckOutcome,
    errors: list[str],
) -> str:
    """Map the check results onto the outcome vocabulary (never over-claims).

    Precedence: the unsigned check is ``_has_signature_value`` - a pack whose
    signature block is absent or not an object, or whose ``value`` is not a
    non-empty string, carries no signature value and is ``unsigned`` first, even
    when its declared format version is unsupported, so it is never ``unchecked``
    and never ``verified``. A pack with a present non-empty signature value is
    NOT unsigned: one whose manifest fails validation or whose envelope declares
    an unsupported format version is ``unchecked`` (an unrecognised version is not
    a tampering claim), and one whose body was tampered with is ``tampered``.
    """
    if not _has_signature_value(pack):
        return OUTCOME_UNSIGNED
    if not _can_verify(pack, signature, manifest, files, public_key_pem):
        return OUTCOME_UNCHECKED
    if not manifest_ok or not envelope_version_ok:
        return OUTCOME_UNCHECKED
    if _any_check_tampered(authorship_ok, files_check, chain_check, exclusion_check):
        return OUTCOME_TAMPERED
    if _any_check_unavailable(files_check, chain_check, exclusion_check):
        return OUTCOME_UNCHECKED
    if _all_checks_ok(files_check, chain_check, exclusion_check, errors):
        return OUTCOME_VERIFIED if _chain_declares_valid(manifest) else OUTCOME_NOT_VERIFIED
    return OUTCOME_TAMPERED


def _any_check_tampered(
    authorship_ok: bool,
    files_check: _CheckOutcome,
    chain_check: _CheckOutcome,
    exclusion_check: _CheckOutcome,
) -> bool:
    return not authorship_ok or files_check.tampered or chain_check.tampered or exclusion_check.tampered


def _any_check_unavailable(
    files_check: _CheckOutcome,
    chain_check: _CheckOutcome,
    exclusion_check: _CheckOutcome,
) -> bool:
    return files_check.unavailable or chain_check.unavailable or exclusion_check.unavailable


def _all_checks_ok(
    files_check: _CheckOutcome,
    chain_check: _CheckOutcome,
    exclusion_check: _CheckOutcome,
    errors: list[str],
) -> bool:
    return files_check.ok and chain_check.ok and exclusion_check.ok and not errors


def _can_verify(
    pack: Mapping[str, Any],
    signature: Mapping[str, Any],
    manifest: Mapping[str, Any],
    files: Mapping[str, Any],
    public_key_pem: str,
) -> bool:
    """Whether verification could actually be carried out on this artefact."""
    if signature.get("algorithm") != "ed25519":
        return False
    if _key_identity_error(signature, public_key_pem) is not None:
        return False
    try:
        canonical_json_bytes(manifest)
    except (TypeError, ValueError):
        return False
    if _embedded_key_unusable(pack):
        return False
    return not _has_oversize_file(manifest, files)


def _chain_declares_valid(manifest: Mapping[str, Any]) -> bool:
    chain = manifest.get(_LIT_4)
    return isinstance(chain, Mapping) and chain.get(_LIT_35) is True


def _validate_manifest(manifest: Mapping[str, Any]) -> list[str]:
    """Structural validation of the signed manifest (fail closed on shape)."""
    errors: list[str] = []
    required = (
        _LIT_23,
        _LIT_22,
        _LIT_11,
        _LIT_6,
        "run_ids",
        _LIT_5,
        _LIT_12,
        _LIT_4,
    )
    errors.extend(f"manifest is missing required field {key!r}" for key in required if key not in manifest)
    errors.extend(_pack_version_errors(manifest))
    if _LIT_12 in manifest and not isinstance(manifest.get(_LIT_12), list):
        errors.append("manifest 'files' must be a list")
    if _LIT_4 in manifest and not isinstance(manifest.get(_LIT_4), Mapping):
        errors.append("manifest 'audit_chain' must be an object")
    redaction = manifest.get(_LIT_29)
    if redaction is not None and not isinstance(redaction, Mapping):
        errors.append("manifest 'redaction' must be an object")
    exclusion = manifest.get(_LIT_10)
    if exclusion is not None:
        errors.extend(_exclusion_manifest_errors(exclusion))
    chain = manifest.get(_LIT_4)
    if isinstance(chain, Mapping):
        required_chain_fields = tuple(field for field in _CHAIN_FIELDS if field not in {_LIT_31, _LIT_17})
        errors.extend(f"manifest audit_chain is missing {field!r}" for field in required_chain_fields if field not in chain)
    errors.extend(_truncation_errors(manifest))
    entries = manifest.get(_LIT_12)
    if isinstance(entries, list):
        errors.extend(_file_entry_errors(entries))
        errors.extend(_run_record_pointer_errors(manifest.get("run_record_file"), entries))
    return errors


def _is_string_list(value: Any) -> bool:
    """Whether *value* is a list whose every item is a string (hashable-safe)."""
    return isinstance(value, list) and not any(not isinstance(item, str) for item in value)


def _exclusion_list_errors(exclusion: Mapping[str, Any]) -> list[str]:
    errors: list[str] = []
    for field in (_LIT_28, _LIT_9):
        value = exclusion.get(field)
        if field in exclusion and not _is_string_list(value):
            errors.append(f"manifest 'exclusion_manifest.{field}' must be a list of strings")
    return errors


def _exclusion_overlap_errors(exclusion: Mapping[str, Any]) -> list[str]:
    redacted = exclusion.get(_LIT_28)
    excluded = exclusion.get(_LIT_9)
    if not (isinstance(redacted, list) and isinstance(excluded, list) and _is_string_list(redacted) and _is_string_list(excluded)):
        return []
    redacted_strings = [item for item in redacted if isinstance(item, str)]
    excluded_strings = [item for item in excluded if isinstance(item, str)]
    overlap = sorted(set(redacted_strings) & set(excluded_strings))
    if not overlap:
        return []
    return ["manifest \x27exclusion_manifest\x27 redacted and excluded fields overlap: " + _LIT_2.join(overlap)]


def _exclusion_manifest_errors(exclusion: Any) -> list[str]:
    """Validate the signed exclusion inventory without over-claiming.

    Type-checks the list fields BEFORE any set operation so a hostile manifest
    carrying an object or array item cannot raise ``TypeError`` (unhashable)
    and escape as a crash: it is a manifest shape error and therefore an
    ``unchecked`` outcome, never a traceback.
    """
    if not isinstance(exclusion, Mapping):
        return ["manifest \x27exclusion_manifest\x27 must be an object"]
    errors = [f"manifest \x27exclusion_manifest\x27 is missing {field!r}" for field in ("version", _LIT_28, _LIT_9, _LIT_27, _LIT_20) if field not in exclusion]
    if exclusion.get("version") != "1":
        errors.append("manifest 'exclusion_manifest.version' must be '1'")
    errors.extend(_exclusion_list_errors(exclusion))
    errors.extend(_exclusion_overlap_errors(exclusion))
    count = exclusion.get(_LIT_27)
    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
        errors.append("manifest 'exclusion_manifest.redacted_event_count' must be a non-negative integer")
    if exclusion.get(_LIT_20) != EXCLUSION_MANIFEST_NOTE:
        errors.append("manifest 'exclusion_manifest.note' does not state the completeness boundary")
    return errors


def _pack_version_got(version: Any) -> str:
    """Render a rejected ``pack_version`` for its refusal message.

    A string is included (via ``repr``, bounded to 64 characters so a hostile
    overlong value cannot flood the errors) so the caller sees the offending
    value, e.g. ``'2'``. A non-string is shown by its type name (``int``,
    ``NoneType``) because its content is not a version candidate.
    """
    if isinstance(version, str):
        shown = version if len(version) <= 64 else version[:64] + "..."
        return repr(shown)
    return type(version).__name__


def _pack_version_field_errors(container: Mapping[str, Any], label: str) -> list[str]:
    """Refuse an unrecognised ``pack_version`` value as ``unchecked``.

    A ``pack_version`` that is not a STRING in :data:`SUPPORTED_PACK_VERSIONS` is a
    contradiction, not a coercion candidate: an integer, list, ``null`` or bool is
    refused rather than compared as its string form, so a payload that merely
    declares a different version can never pass this format's checks and report
    ``verified``. A pack from a newer format is refused too, deliberately: a
    verifier that lacks that format's rules must fail closed (``unchecked``)
    instead of attempting it and risking a false ``verified``. An absent field
    returns no error here so the missing-field reason (manifest) or the manifest's
    own declaration (envelope) is used instead.
    """
    if _LIT_23 not in container:
        return []
    version = container.get(_LIT_23)
    if isinstance(version, str) and version in SUPPORTED_PACK_VERSIONS:
        return []
    supported = _LIT_2.join(sorted(SUPPORTED_PACK_VERSIONS))
    return [f"{label} 'pack_version' must be a supported version string (supported: {supported}); got {_pack_version_got(version)}"]


def _pack_version_errors(manifest: Mapping[str, Any]) -> list[str]:
    """Validate the signed manifest's ``pack_version``."""
    return _pack_version_field_errors(manifest, "manifest")


def _envelope_pack_version_errors(pack: Mapping[str, Any], manifest: Mapping[str, Any]) -> list[str]:
    """Validate the top-level envelope's ``pack_version`` when it declares one.

    The exported pack carries ``pack_version`` both at the top level and inside
    the signed manifest. The envelope's copy is not signed, but a pack whose
    envelope declares an unsupported or non-string version is still not this
    build's format, so it is refused as ``unchecked`` under the same
    string-membership rule. An absent envelope field relies on the manifest.

    Checked only when the manifest's own ``pack_version`` is valid: when both
    carry the same unsupported value the manifest error already refuses the pack,
    and a second near-identical envelope error would be double-reporting.
    """
    if _pack_version_errors(manifest):
        return []
    return _pack_version_field_errors(pack, "envelope")


def _declares_truncated(chain: Any) -> bool:
    return isinstance(chain, Mapping) and chain.get(_LIT_33) is True


def _truncation_errors(manifest: Mapping[str, Any]) -> list[str]:
    """Validate the optional truncation descriptor against the chain claim."""
    chain = manifest.get(_LIT_4)
    truncated = _declares_truncated(chain)
    truncation = manifest.get("truncation")
    if truncation is None:
        if truncated:
            return ["manifest declares a truncated audit chain but carries no \x27truncation\x27 descriptor"]
        return []
    if not isinstance(truncation, Mapping):
        return ["manifest \x27truncation\x27 must be an object"]
    if not truncated:
        return ["manifest carries a \x27truncation\x27 descriptor but its audit chain is not truncated"]
    errors = [f"manifest \x27truncation\x27 is missing {field!r}" for field in _TRUNCATION_REQUIRED_FIELDS if field not in truncation]
    if errors:
        return errors
    return _truncation_value_errors(truncation)


def _as_count(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def _truncation_value_errors(truncation: Mapping[str, Any]) -> list[str]:
    """Value-check a truncation descriptor whose required fields are present."""
    errors: list[str] = []
    if truncation.get(_LIT_7) not in _DROPPED_END_VALUES:
        errors.append("manifest 'truncation.dropped_end' must be 'oldest' or 'mixed'")
    dropped = _as_count(truncation.get("dropped_event_count"))
    retained = _as_count(truncation.get(_LIT_30))
    total = _as_count(truncation.get("total_event_count"))
    pinned = _as_count(truncation.get("pinned_event_count"))
    if dropped is None or retained is None or total is None or pinned is None:
        errors.append("manifest \x27truncation\x27 counts must be non-negative integers")
        return errors
    if dropped < 1:
        errors.append("manifest 'truncation.dropped_event_count' must be at least 1")
    if retained < 1:
        errors.append("manifest 'truncation.retained_event_count' must be at least 1")
    if dropped + retained != total:
        errors.append("manifest \x27truncation\x27 counts do not reconcile")
    if pinned > retained:
        errors.append("manifest 'truncation.pinned_event_count' exceeds the retained event count")
    if not isinstance(truncation.get(_LIT_14), str):
        errors.append("manifest 'truncation.first_retained_id' must name the first retained event")
    anchor = truncation.get(_LIT_15)
    if anchor is not None and not isinstance(anchor, str):
        errors.append("manifest 'truncation.first_retained_previous_hash' must be a string or null")
    if dropped >= 1 and truncation.get(_LIT_7) == _DROPPED_END_OLDEST and anchor is None:
        errors.append("manifest \x27truncation\x27 claims an oldest-prefix drop but retains an event with no recorded predecessor")
    return errors


def _run_record_pointer_errors(run_record_file: Any, entries: list[Any]) -> list[str]:
    """Validate the optional ``run_record_file`` pointer."""
    if run_record_file is None:
        return []
    if not isinstance(run_record_file, str):
        return ["manifest \x27run_record_file\x27 must be a string"]
    listed = {entry.get(_LIT_24) for entry in entries if isinstance(entry, Mapping)}
    if run_record_file not in listed:
        return ["manifest names a run record file that is not in the file list"]
    return []


def _file_entry_errors(entries: list[Any]) -> list[str]:
    """Shape-check each manifest file entry (path/sha256 strings, integer size)."""
    errors: list[str] = []
    for entry in entries:
        if not isinstance(entry, Mapping):
            errors.append("manifest file entries must be objects")
            continue
        if not all(isinstance(entry.get(field), str) for field in (_LIT_24, "sha256")):
            errors.append("manifest file entries need string 'path' and \x27sha256\x27")
        size = entry.get(_LIT_32)
        if isinstance(size, bool) or not isinstance(size, int):
            errors.append("manifest file entries need an integer 'size'")
        elif size < 0:
            errors.append("manifest file entries need a non-negative 'size'")
    return errors


def check_authorship(
    manifest: Mapping[str, Any],
    signature: Mapping[str, Any],
    public_key_pem: str,
    errors: list[str],
) -> bool:
    """Verify the Ed25519 signature over the canonical *manifest*."""
    if signature.get("algorithm") != "ed25519":
        errors.append("signature block does not declare the ed25519 algorithm")
        return False
    signature_value = signature.get(_LIT_36)
    if not isinstance(signature_value, str) or not signature_value:
        errors.append("signature block carries no signature value")
        return False
    key_identity_error = _key_identity_error(signature, public_key_pem)
    if key_identity_error is not None:
        errors.append(key_identity_error)
        return False
    try:
        payload = canonical_json_bytes(manifest)
    except (TypeError, ValueError) as exc:
        errors.append(f"manifest cannot be canonicalised for verification: {exc}")
        return False
    if not _verify_signature(public_key_pem, payload, signature_value):
        errors.append("manifest signature did not verify under the supplied public key")
        return False
    return True


def check_embedded_key(pack: Mapping[str, Any], public_key_pem: str, errors: list[str]) -> None:
    """Record an error when the embedded key differs from the supplied key."""
    embedded = pack.get("verification_key")
    if not isinstance(embedded, Mapping):
        return
    embedded_pem = embedded.get("public_key_pem")
    if not isinstance(embedded_pem, str) or not embedded_pem:
        return
    supplied_fingerprint = _usable_key_fingerprint(public_key_pem)
    if supplied_fingerprint is None:
        return
    embedded_fingerprint = _usable_key_fingerprint(embedded_pem)
    if embedded_fingerprint is None:
        errors.append("embedded verification key is not a usable PEM public key")
        return
    if embedded_fingerprint != supplied_fingerprint:
        errors.append("the artefact's embedded verification key is not the key supplied for verification")


def _check_files(manifest: Mapping[str, Any], files: Mapping[str, Any], errors: list[str]) -> _CheckOutcome:
    expected = _expected_files(manifest)
    if expected is None:
        return _CheckOutcome(ok=False, tampered=False, unavailable=True)
    ok = True
    tampered = False
    unavailable = False
    for path, (digest, size) in expected.items():
        if size > _MAX_FILE_BYTES or _blob_oversize(files, path):
            errors.append(f"bundle file {path!r} is too large to verify")
            ok = False
            unavailable = True
            continue
        content = _file_bytes(files, path)
        if content is None:
            errors.append(f"bundle is missing file {path!r} listed in the manifest")
            ok = False
            unavailable = True
            continue
        if sha256_hex(content) != digest:
            errors.append(f"file {path!r} digest does not match the signed manifest")
            ok = False
            tampered = True
        elif len(content) != size:
            errors.append(f"file {path!r} size does not match the signed manifest")
            ok = False
            tampered = True
    for path in set(_string_keys(files)) - set(expected):
        errors.append(f"bundle contains unlisted file {path!r}")
        ok = False
        tampered = True
    return _CheckOutcome(ok=ok, tampered=tampered, unavailable=unavailable)


def _check_chain(manifest: Mapping[str, Any], files: Mapping[str, Any], errors: list[str]) -> _CheckOutcome:
    events_path = manifest.get(_LIT_5)
    if not isinstance(events_path, str):
        errors.append("manifest 'audit_events_file' is not a string")
        return _CheckOutcome(ok=False, tampered=False, unavailable=True)
    if _blob_oversize(files, events_path):
        errors.append(f"the audit-events file {events_path!r} is too large to verify")
        return _CheckOutcome(ok=False, tampered=False, unavailable=True)
    content = _file_bytes(files, events_path)
    if content is None:
        errors.append(f"bundle is missing the audit-events file {events_path!r}")
        return _CheckOutcome(ok=False, tampered=False, unavailable=True)
    try:
        events = decode_ndjson(content)
    except ValueError as exc:
        errors.append(f"audit-events file could not be decoded: {exc}")
        return _CheckOutcome(ok=False, tampered=False, unavailable=True)

    chain = manifest.get(_LIT_4)
    if not isinstance(chain, Mapping):
        return _CheckOutcome(ok=False, tampered=False, unavailable=True)
    scope = chain.get(_LIT_31, _LIT_21)
    signed_chain = dict(chain)
    signed_chain.setdefault(_LIT_31, _LIT_21)
    signed_chain.setdefault(_LIT_17, 0)
    recomputed = recompute_chain(
        events,
        str(manifest.get(_LIT_22)),
        truncated=_declares_truncated(chain),
        scope=scope if isinstance(scope, str) else _LIT_21,
    )
    mismatches = [field for field in _CHAIN_FIELDS if recomputed.get(field) != signed_chain.get(field)]
    if mismatches:
        errors.append("re-derived audit chain disagrees with the signed manifest on: " + _LIT_2.join(mismatches))
        return _CheckOutcome(ok=False, tampered=True, unavailable=False)
    anchor_errors = _truncation_anchor_errors(manifest, events)
    if anchor_errors:
        errors.extend(anchor_errors)
        return _CheckOutcome(ok=False, tampered=True, unavailable=False)
    return _CheckOutcome(ok=True, tampered=False, unavailable=False)


def _collect_sentinel_fields(node: Any, fields: set[str], *, provenance: bool = False) -> None:
    if isinstance(node, Mapping):
        for key, item in node.items():
            if key == "field_provenance" and _collect_provenance_sentinel_fields(item, fields, provenance):
                continue
            if item == _REDACTED_SENTINEL and key in _REDACTED_FIELD_VOCABULARY:
                fields.add(key)
            else:
                _collect_sentinel_fields(item, fields, provenance=provenance)
    elif isinstance(node, list):
        for item in node:
            _collect_sentinel_fields(item, fields, provenance=provenance)


def _add_vocabulary_field(field_name: Any, fields: set[str]) -> None:
    if isinstance(field_name, str):
        key_name = field_name.rsplit(".", 1)[-1]
        if key_name in _REDACTED_FIELD_VOCABULARY:
            fields.add(key_name)


def _collect_provenance_sentinel_fields(item: Any, fields: set[str], provenance: bool) -> bool:
    if not (provenance and isinstance(item, list)):
        return False
    for entry in item:
        if not isinstance(entry, Mapping):
            continue
        entry_value = entry.get(_LIT_36)
        if entry_value == _REDACTED_SENTINEL:
            _add_vocabulary_field(entry.get("field"), fields)
        elif isinstance(entry_value, (Mapping, list)):
            _collect_sentinel_fields(entry_value, fields, provenance=provenance)
    return True


def _collect_unredacted_fields(node: Any, fields: set[str], *, provenance: bool = False) -> None:
    if isinstance(node, Mapping):
        for key, item in node.items():
            if key == "field_provenance" and _collect_provenance_unredacted_fields(item, fields, provenance):
                continue
            if key in _REDACTED_FIELD_VOCABULARY:
                if item != _REDACTED_SENTINEL:
                    fields.add(key)
                continue
            _collect_unredacted_fields(item, fields, provenance=provenance)
    elif isinstance(node, list):
        for item in node:
            _collect_unredacted_fields(item, fields, provenance=provenance)


def _collect_provenance_unredacted_fields(item: Any, fields: set[str], provenance: bool) -> bool:
    if not (provenance and isinstance(item, list)):
        return False
    for entry in item:
        if not isinstance(entry, Mapping):
            continue
        entry_value = entry.get(_LIT_36)
        if entry_value is not None and entry_value != _REDACTED_SENTINEL:
            _add_vocabulary_field(entry.get("field"), fields)
        if isinstance(entry_value, (Mapping, list)):
            _collect_unredacted_fields(entry_value, fields, provenance=provenance)
    return True


def _collect_keys(node: Any, keys: set[Any], *, skip_top: frozenset[str] = frozenset()) -> None:
    if isinstance(node, Mapping):
        for key, item in node.items():
            if skip_top and key in skip_top:
                continue
            keys.add(key)
            _collect_keys(item, keys)
    elif isinstance(node, list):
        for item in node:
            _collect_keys(item, keys)


def _check_exclusion_manifest(manifest: Mapping[str, Any], files: Mapping[str, Any], errors: list[str]) -> _CheckOutcome:
    """Verify the signed exclusion manifest is complete for the redacted artefacts.

    Every sentinel-redacted field in the bundle files (and the manifest's own
    redacted exporter identity) must be enumerated in ``redacted_fields`` and
    every enumerated redacted field must actually appear redacted.
    ``excluded_fields`` is the run-record omission inventory: every field in the
    canonical excluded vocabulary must be enumerated, every declared excluded
    field must be absent from the TOP LEVEL of ``run-record.json``, and the
    never-exported data fields (run input and raw-output/telemetry/run-IO keys)
    must be absent from every audit-event payload and from ``run-record.json``
    outside its ``binding_snapshot`` subtree, at any depth. The
    ``binding_snapshot`` subtree is skipped because its ``binding_config``
    carries model-backend ``default_params`` verbatim (a documented stub-backend
    parameter is ``fixture_map``), so a nested key there is user configuration,
    not a leaked run column; likewise a nested config key such as ``updated_at``
    or ``dispatcher`` inside ``binding_snapshot.binding_config`` is user data,
    not a run-record field.
    """
    exclusion = manifest.get(_LIT_10)
    if not isinstance(exclusion, Mapping):
        return _CheckOutcome(ok=True, tampered=False, unavailable=False)
    declared_redacted = exclusion.get(_LIT_28)
    declared_excluded = exclusion.get(_LIT_9)
    if not isinstance(declared_redacted, list) or not isinstance(declared_excluded, list):
        return _CheckOutcome(ok=True, tampered=False, unavailable=False)
    events_path = manifest.get(_LIT_5)
    if not isinstance(events_path, str):
        return _CheckOutcome(ok=False, tampered=False, unavailable=True)
    content = _file_bytes(files, events_path)
    if content is None:
        errors.append("cannot check exclusion manifest completeness: the audit-events file is unavailable")
        return _CheckOutcome(ok=False, tampered=False, unavailable=True)
    try:
        events = decode_ndjson(content)
    except ValueError as exc:
        errors.append(f"cannot check exclusion manifest completeness: audit-events file could not be decoded: {exc}")
        return _CheckOutcome(ok=False, tampered=False, unavailable=True)
    observed: set[str] = set()
    unredacted: set[str] = set()
    artefact_keys: set[Any] = set()
    event_sentinel_count = 0
    for event in events:
        payload = event.get(_LIT_25)
        _collect_keys(payload, artefact_keys)
        event_fields: set[str] = set()
        _collect_sentinel_fields(payload, event_fields, provenance=True)
        _collect_unredacted_fields(payload, unredacted, provenance=True)
        if event_fields:
            event_sentinel_count += 1
        observed |= event_fields

    record_top_keys, record_ok = _collect_run_record_artefacts(manifest, files, errors, observed, unredacted, artefact_keys)
    if not record_ok:
        return _CheckOutcome(ok=False, tampered=False, unavailable=True)

    if manifest.get(_LIT_11) == _REDACTED_SENTINEL:
        observed.add(_LIT_11)
    declared_redacted_set = {item for item in declared_redacted if isinstance(item, str)}
    declared_excluded_set = {item for item in declared_excluded if isinstance(item, str)}
    return _exclusion_comparison_outcome(
        manifest,
        exclusion,
        declared_redacted_set,
        declared_excluded_set,
        observed,
        unredacted,
        record_top_keys,
        artefact_keys,
        event_sentinel_count,
        errors,
    )


def _collect_run_record_artefacts(
    manifest: Mapping[str, Any],
    files: Mapping[str, Any],
    errors: list[str],
    observed: set[str],
    unredacted: set[str],
    artefact_keys: set[Any],
) -> tuple[set[Any], bool]:
    run_record_file = manifest.get("run_record_file")
    if not isinstance(run_record_file, str):
        return set(), True
    record_content = _file_bytes(files, run_record_file)
    if record_content is None:
        errors.append("cannot check exclusion manifest completeness: the run record file is unavailable")
        return set(), False
    try:
        record = json.loads(record_content)
    except (ValueError, RecursionError) as exc:
        errors.append(f"cannot check exclusion manifest completeness: run record could not be decoded: {exc}")
        return set(), False
    record_top_keys = set(record) if isinstance(record, Mapping) else set()
    record_keys: set[Any] = set()
    _collect_keys(record, record_keys, skip_top=frozenset({"binding_snapshot"}))
    artefact_keys |= record_keys
    _collect_sentinel_fields(record, observed, provenance=True)
    _collect_unredacted_fields(record, unredacted, provenance=True)
    return record_top_keys, True


def _exclusion_manifest_consistency_errors(manifest: Mapping[str, Any], exclusion: Mapping[str, Any]) -> list[str]:
    redaction = manifest.get(_LIT_29)
    if not isinstance(redaction, Mapping):
        return []
    errors: list[str] = []
    if redaction.get(_LIT_28) != exclusion.get(_LIT_28):
        errors.append("manifest 'exclusion_manifest.redacted_fields' disagrees with the signed redaction descriptor")
    if redaction.get(_LIT_27) != exclusion.get(_LIT_27):
        errors.append("manifest 'exclusion_manifest.redacted_event_count' disagrees with the signed redaction descriptor")
    return errors


def _exclusion_comparison_outcome(
    manifest: Mapping[str, Any],
    exclusion: Mapping[str, Any],
    declared_redacted: set[str],
    declared_excluded: set[str],
    observed: set[str],
    unredacted: set[str],
    record_top_keys: set[Any],
    artefact_keys: set[Any],
    event_sentinel_count: int,
    errors: list[str],
) -> _CheckOutcome:
    tampered = False
    if unredacted:
        errors.append("sensitive field(s) present unredacted in the artefacts: " + _LIT_2.join(sorted(unredacted)))
        tampered = True
    unenumerated = sorted(observed - declared_redacted)
    if unenumerated:
        errors.append("exclusion manifest does not enumerate redacted field(s) present in the artefacts: " + _LIT_2.join(unenumerated))
        tampered = True
    not_observed = sorted(declared_redacted - observed)
    if not_observed:
        errors.append("exclusion manifest enumerates redacted field(s) not found redacted in the artefacts: " + _LIT_2.join(not_observed))
        tampered = True
    unenumerated_excluded = sorted(set(PACK_EXCLUDED_FIELDS) - declared_excluded)
    if unenumerated_excluded:
        errors.append("exclusion manifest does not enumerate excluded field(s) the exporter omits: " + _LIT_2.join(unenumerated_excluded))
        tampered = True
    leaked = sorted((declared_excluded & record_top_keys) | (PACK_NEVER_EXPORTED_FIELDS & artefact_keys))
    if leaked:
        errors.append("exclusion manifest declares excluded field(s) present in the artefacts: " + _LIT_2.join(leaked))
        tampered = True
    declared_count = exclusion.get(_LIT_27)
    if isinstance(declared_count, int) and not isinstance(declared_count, bool) and declared_count != event_sentinel_count:
        errors.append(f"exclusion manifest 'redacted_event_count' ({declared_count}) does not match the {event_sentinel_count} event(s) containing redacted fields")
        tampered = True
    consistency = _exclusion_manifest_consistency_errors(manifest, exclusion)
    if consistency:
        errors.extend(consistency)
        tampered = True
    return _CheckOutcome(ok=not tampered, tampered=tampered, unavailable=False)


def _truncation_anchor_errors(manifest: Mapping[str, Any], events: list[dict[str, Any]]) -> list[str]:
    """Cross-check the signed truncation descriptor for consistency with the events."""
    truncation = manifest.get("truncation")
    if not isinstance(truncation, Mapping):
        return []
    errors: list[str] = []
    if truncation.get(_LIT_30) != len(events):
        errors.append("manifest 'truncation.retained_event_count' does not match the events file")
    first: Mapping[str, Any] = events[0] if events else {}
    if first.get(_LIT_19) != truncation.get(_LIT_14):
        errors.append("manifest 'truncation.first_retained_id' does not name the first exported event")
    if first.get(_LIT_26) != truncation.get(_LIT_15):
        errors.append("manifest 'truncation.first_retained_previous_hash' does not match the first exported event's predecessor")
    return errors


def _expected_files(manifest: Mapping[str, Any]) -> dict[str, tuple[str, int]] | None:
    entries = manifest.get(_LIT_12)
    if not isinstance(entries, list):
        return None
    expected: dict[str, tuple[str, int]] = {}
    for entry in entries:
        if not isinstance(entry, Mapping):
            return None
        path = entry.get(_LIT_24)
        digest = entry.get("sha256")
        size = entry.get(_LIT_32)
        if not isinstance(path, str) or not isinstance(digest, str):
            return None
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            return None
        expected[path] = (digest, size)
    return expected


def _file_bytes(files: Mapping[str, Any], path: str) -> bytes | None:
    blob = files.get(path)
    if not isinstance(blob, Mapping):
        return None
    content_b64 = blob.get("content_b64")
    if not isinstance(content_b64, str):
        return None
    if len(content_b64) > _MAX_BASE64_CHARS:
        return None
    try:
        return base64.b64decode(content_b64, validate=True)
    except ValueError:
        return None


def _string_keys(files: Mapping[str, Any]) -> list[str]:
    return [key for key in files if isinstance(key, str)]


def _has_signature_value(pack: Mapping[str, Any]) -> bool:
    """Whether the artefact carries a non-empty signature value to check."""
    signature = pack.get("signature")
    if not isinstance(signature, Mapping):
        return False
    value = signature.get(_LIT_36)
    return isinstance(value, str) and bool(value)


def _key_identity_error(signature: Mapping[str, Any], public_key_pem: str) -> str | None:
    """The reason the signature's declared key id cannot be tied to *public_key_pem*."""
    expected = _usable_key_fingerprint(public_key_pem)
    if expected is None:
        return "the supplied verification key is not a usable PEM public key"
    declared = signature.get("key_id")
    if not isinstance(declared, str) or not declared:
        return "signature block carries no key id, so the signing key cannot be confirmed"
    if declared != expected:
        return "signature block names an unknown key id; it does not match the supplied verification key"
    return None


def _embedded_key_unusable(pack: Mapping[str, Any]) -> bool:
    """Whether the artefact embeds a public key that cannot be parsed."""
    embedded = pack.get("verification_key")
    if not isinstance(embedded, Mapping):
        return False
    encoded = embedded.get("public_key_pem")
    if not isinstance(encoded, str) or not encoded:
        return False
    return _usable_key_fingerprint(encoded) is None


def _blob_oversize(files: Mapping[str, Any], path: str) -> bool:
    """Whether the stored base64 for *path* is beyond the decode ceiling."""
    blob = files.get(path)
    if not isinstance(blob, Mapping):
        return False
    content_b64 = blob.get("content_b64")
    return isinstance(content_b64, str) and len(content_b64) > _MAX_BASE64_CHARS


def _has_oversize_file(manifest: Mapping[str, Any], files: Mapping[str, Any]) -> bool:
    """Whether a manifest-LISTED bundle file exceeds the decode ceiling."""
    entries = manifest.get(_LIT_12)
    if not isinstance(entries, list):
        return False
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        size = entry.get(_LIT_32)
        if isinstance(size, int) and not isinstance(size, bool) and size > _MAX_FILE_BYTES:
            return True
        path = entry.get(_LIT_24)
        if isinstance(path, str) and isinstance(files, Mapping) and _blob_oversize(files, path):
            return True
    return False


# ---------------------------------------------------------------------------
# Self-check (facts and instructions only - never a verdict about this file)
# ---------------------------------------------------------------------------


def _write_out(out: TextIO, text: str) -> None:
    """Write *text* to *out* exactly, never substituting a character.

    The self-check prints the verifier's own absolute path and the by-hand
    commands that name it. On a stream whose codec cannot represent that path (a
    cp1252 console, a legacy redirect) the default strict handler would raise
    :class:`UnicodeEncodeError` mid-print and escape as a traceback. Writing the
    exact UTF-8 bytes straight to ``out.buffer`` - the normal case for
    ``sys.stdout`` and ``sys.stderr`` - makes the path and the commands exact
    whatever codec the text stream itself carries, and ``errors="surrogateescape"``
    means a path byte Python could only represent as a surrogate round-trips to its
    real byte instead of being substituted.

    A stream with no ``buffer`` (an in-memory test double, a bare wrapper) is
    written only when its own codec can represent the text strictly: the text is
    strict-encoded first, so a character it cannot represent raises here and
    reaches the ``main`` boundary as exit ``7`` - there is no silent substitution
    on any path. A write that still fails (a broken pipe, a closed stream) is left
    to propagate to the boundary, which reports the reason and returns exit ``7``.
    This is only used by the self-check output; the pack path writes directly,
    exactly as it always has, so machine-readable output is never altered.
    """
    buffer = getattr(out, "buffer", None)
    if buffer is not None:
        buffer.write(text.encode(_LIT_34, errors="surrogateescape"))
        return
    encoding = getattr(out, "encoding", None)
    if isinstance(encoding, str):
        # A stream with a lossy codec would silently substitute a character; check
        # strict encodability first so the failure reaches the boundary as exit 7.
        text.encode(encoding, errors="strict")
    out.write(text)


def running_file_path() -> Path:
    """The path of the file this verifier is running from, as an absolute path.

    A frozen (bundled) executable is ``sys.executable``; a plain script run is
    its own ``__file__``. The path is resolved so the printed by-hand command can
    be pasted into a shell from any working directory.
    """
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve()
    return Path(__file__).resolve()


def sha256_file(path: Path) -> str:
    """Return the lowercase hex SHA-256 of *path*'s bytes."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def normalize_expected_digest(value: str) -> str:
    """Normalise a supplied digest: drop an optional ``sha256:`` prefix, lowercase.

    The prefix and the hex are compared case-insensitively, so
    ``SHA256:ABCDEF`` and ``abcdef`` denote the same digest.
    """
    text = value.strip()
    if text[: len(_SHA256_PREFIX)].lower() == _SHA256_PREFIX:
        text = text[len(_SHA256_PREFIX) :]
    return text.strip().lower()


def _parse_checksum_entries(text: str) -> list[tuple[str, str]]:
    """Parse a ``SHA256SUMS``-style file into ``(digest, filename)`` pairs.

    Accepts the coreutils shape (``<hex>  <name>`` or ``<hex> *<name>``). Blank
    and ``#``-comment lines are ignored, as is any line that is not a digest plus
    a name.
    """
    entries: list[tuple[str, str]] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        digest, name = parts
        name = name.removeprefix("*")
        entries.append((normalize_expected_digest(digest), name.strip()))
    return entries


def _posix_single_quote(text: str) -> str:
    """Quote *text* as a POSIX shell single-quoted string.

    Inside single quotes every character is literal, so a path containing ``$``,
    a backtick or a space is passed through unchanged. The one character a single
    quote cannot hold is the single quote itself, which the standard
    ``'\\''`` sequence closes, escapes and reopens.
    """
    return _LIT_1 + text.replace(_LIT_1, "'\\''") + _LIT_1


def _powershell_single_quote(text: str) -> str:
    """Quote *text* as a PowerShell single-quoted string.

    Inside a PowerShell single-quoted string every character is literal - ``$``
    is not expanded, a backtick is not an escape, and ``[`` is not a wildcard
    (``Get-FileHash -LiteralPath`` does not glob it anyway). The only escape is a
    single quote, written as two single quotes.
    """
    return _LIT_1 + text.replace(_LIT_1, "''") + _LIT_1


def self_check_facts(path: Path, digest: str) -> str:
    """Render the self-check facts and the by-hand reproduction command.

    Facts only: no ``OK``, no ``valid``, no tick. The by-hand commands reproduce
    the digest without running this code at all. The path is single-quoted for
    each shell so a legal path containing shell metacharacters (``$``, a backtick,
    ``%``, ``[``) is passed through literally and the command still names the real
    file.
    """
    path_text = str(path)
    lines = [
        "verify_evidence_pack.py self-check",
        _LIT_0,
        f"tool version:          {TOOL_VERSION}",
        f"pack format:           {', '.join(sorted(SUPPORTED_PACK_VERSIONS))} (enforced)",
        f"file:                  {path_text}",
        f"{_SHA256_PREFIX}                {digest}",
        _LIT_0,
        "Reproduce the digest by hand (compare it to the sha256 line above):",
        f"  Linux:   sha256sum {_posix_single_quote(path_text)}",
        f"  macOS:   shasum -a 256 {_posix_single_quote(path_text)}",
        f"  Windows: (Get-FileHash -LiteralPath {_powershell_single_quote(path_text)} -Algorithm SHA256).Hash",
        _LIT_0,
        "This catches corruption and a swapped file. It does NOT prove an",
        "uncompromised build. The stronger anchors are the signed release manifest,",
        "build provenance, and reading this script itself.",
    ]
    return _LIT_3.join(lines) + _LIT_3


def _report_digest_comparison(out: TextIO, digest: str, expected: str) -> int:
    """Compare *digest* against *expected*, stating the comparison as a fact."""
    _write_out(out, f"expected digest:       {expected}\n")
    if digest == expected:
        _write_out(out, "comparison:            the file digest equals the expected digest\n")
        return EXIT_VERIFIED
    _write_out(out, "comparison:            the file digest does NOT equal the expected digest\n")
    return EXIT_SELF_CHECK_FAILED


def _compare_against_checksums(out: TextIO, path: Path, digest: str, checksums_path: Path) -> int:
    """Compare *digest* against the entry for *path*'s name in *checksums_path*."""
    try:
        size = checksums_path.stat().st_size
    except OSError as exc:
        _write_out(out, f"could not read the checksum file {checksums_path}: {exc}\n")
        return EXIT_SELF_CHECK_FAILED
    if size > _MAX_CHECKSUMS_BYTES:
        _write_out(
            out,
            f"the checksum file {checksums_path} is larger than {_MAX_CHECKSUMS_BYTES} bytes; refusing to read it\n",
        )
        return EXIT_SELF_CHECK_FAILED
    try:
        # ``utf-8-sig`` drops a byte-order mark, so a BOM-prefixed SHA256SUMS does
        # not turn the first digest token into "\ufeff<hex>" and fail the match.
        text = checksums_path.read_text(encoding="utf-8-sig")  # NOSONAR pythonsecurity:S8707: operator-supplied --checksums CLI path in a local offline verifier, not untrusted input - reading the file the operator chose to compare against is the tool's purpose
    except (OSError, UnicodeDecodeError) as exc:
        _write_out(out, f"could not read the checksum file {checksums_path}: {exc}\n")
        return EXIT_SELF_CHECK_FAILED
    basename = path.name
    listed = sorted({entry for entry, name in _parse_checksum_entries(text) if Path(name).name == basename})
    if not listed:
        _write_out(out, f"checksum file:         {checksums_path} (no entry names {basename})\n")
        return EXIT_SELF_CHECK_FAILED
    _write_out(out, f"checksum file:         {checksums_path}\n")
    for value in listed:
        _write_out(out, f"  listed digest:       {value}\n")
    if digest in listed:
        _write_out(out, "comparison:            the file digest equals the listed digest\n")
        return EXIT_VERIFIED
    _write_out(out, "comparison:            the file digest does NOT equal the listed digest\n")
    return EXIT_SELF_CHECK_FAILED


def run_self_check(
    *,
    expect_digest: str | None,
    checksums_path: Path | None,
    out: TextIO,
) -> int:
    """Report this verifier's own facts, then apply the one pass/fail comparison.

    Prints facts and the by-hand reproduction command only - never a verdict about
    the file's integrity. ``0`` is returned only when a supplied comparison
    matched. A bare run compares nothing and returns ``6``, so `facts printed` can
    never be read as `verified`. A failed comparison - a mismatch, an unreadable or
    oversized checksum file, a checksum file with no entry for this file, or this
    file being unreadable - returns ``5``. This function never returns ``1``; an
    unexpected error it raises is caught at the ``main`` boundary and reported as
    ``7``.
    """
    path = running_file_path()
    try:
        digest = sha256_file(path)
    except OSError as exc:
        _write_out(out, f"could not read the verifier file {path}: {exc}\n")
        return EXIT_SELF_CHECK_FAILED
    _write_out(out, self_check_facts(path, digest))
    if expect_digest is not None:
        return _report_digest_comparison(out, digest, normalize_expected_digest(expect_digest))
    if checksums_path is not None:
        return _compare_against_checksums(out, path, digest, checksums_path)
    _write_out(
        out,
        "comparison:            none - supply --expect-digest or --checksums to compare\n",
    )
    return EXIT_SELF_CHECK_NO_COMPARISON


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def exit_code_for_result(result: OfflineVerificationResult) -> int:
    """Map a verification result onto the outcome exit-code vocabulary."""
    codes = {
        OUTCOME_VERIFIED: EXIT_VERIFIED,
        OUTCOME_TAMPERED: EXIT_TAMPERED,
        OUTCOME_UNCHECKED: EXIT_UNCHECKED,
        OUTCOME_UNSIGNED: EXIT_UNSIGNED,
        OUTCOME_NOT_VERIFIED: EXIT_NOT_VERIFIED,
    }
    return codes.get(result.outcome, EXIT_TAMPERED)


def format_result(result: OfflineVerificationResult) -> str:
    """Render a verification result for a human (non-JSON output)."""
    descriptions = {
        OUTCOME_VERIFIED: (OUTCOME_VERIFIED, "the pack is intact and its evidence is verified"),
        OUTCOME_TAMPERED: (OUTCOME_TAMPERED, "a value contradicts the signed manifest"),
        OUTCOME_UNCHECKED: ("unchecked", "verification could not be completed on this input"),
        OUTCOME_UNSIGNED: ("unsigned", "the artefact carries no signature"),
        OUTCOME_NOT_VERIFIED: (
            "not verified",
            "integrity is intact, but the pack's signed audit chain does not declare the evidence verified",
        ),
    }
    label, reason = descriptions.get(
        result.outcome,
        (result.outcome or "unknown", "the verification outcome is not recognised"),
    )
    status = {True: "ok", False: "FAILED"}
    lines = [
        "VALID" if result.valid else "INVALID",
        f"  outcome:     {label} - {reason}",
        f"  authorship:  {status[result.authorship_ok]}",
        f"  files:       {status[result.files_ok]}",
        f"  audit chain: {status[result.chain_ok]}",
        f"  manifest:    {status[result.manifest_ok]}",
    ]
    if result.exclusion_manifest:
        note = result.exclusion_manifest.get(_LIT_20)
        lines.append(f"  exclusions:   signed manifest present; {note}")
    exclusion_degraded = result.exclusion_manifest.get(_LIT_37) is True if result.exclusion_manifest else False
    if result.capture_degraded is True or exclusion_degraded:
        degraded_note = result.capture_degraded_note
        if not degraded_note and result.exclusion_manifest:
            degraded_note = result.exclusion_manifest.get(_LIT_39)
        if not isinstance(degraded_note, str) or not degraded_note:
            degraded_note = _CAPTURE_DEGRADED_FALLBACK_NOTE
        lines.append(f"  capture degraded: yes - {degraded_note}")
    if result.redaction:
        rule_set = result.redaction.get("rule_set")
        rule_set_text = _LIT_2.join(map(str, rule_set)) if isinstance(rule_set, (list, tuple)) else _LIT_0
        event_count = result.redaction.get(_LIT_27)
        count = event_count if isinstance(event_count, int) and not isinstance(event_count, bool) else 0
        lines.append(f"  redaction:   applied (rule set: {rule_set_text}; {count} event(s); chain re-derived over redacted events - proves integrity of the redacted set, not linkage to the unredacted source)")
    lines.extend(f"  error: {message}" for message in result.errors)
    return _LIT_3.join(lines)


class _ArtefactReadError(Exception):
    """A read failure that must read as `could not check`, not `tampered`."""


def _read_json_object(path: Path, label: str) -> dict[str, Any]:
    # ``path`` is the pack path the operator supplies when running this offline
    # verifier on their own machine (a CLI argument), so Sonar's S8707
    # path-traversal taint flow is a false positive: a caller who can pass the
    # argument can already read that path directly. Same convention as
    # ``scripts/provider_contract_probe_report.py``.
    try:
        document = json.loads(path.read_text(encoding=_LIT_34))  # NOSONAR pythonsecurity:S8707
    except (OSError, ValueError, RecursionError) as exc:
        # ``ValueError`` covers a malformed document and a value Python's JSON
        # decoder refuses (a >4300-digit integer exceeds the int-string limit);
        # ``RecursionError`` covers a pathologically nested document. Both are a
        # read failure (`could not check`), never a traceback.
        raise _ArtefactReadError(f"could not read the {label} {path}: {exc}") from exc
    if not isinstance(document, dict):
        raise _ArtefactReadError(f"the {label} root must be a JSON object")
    return document


def _read_public_key(path: Path) -> str:
    # ``path`` is the ``--public-key`` CLI argument the operator supplies when
    # running this offline verifier, so Sonar's S8707 path-traversal taint flow
    # is a false positive: a caller who can pass the argument can already read
    # that path directly. Same convention as
    # ``scripts/provider_contract_probe_report.py``.
    try:
        return path.read_text(encoding=_LIT_34)  # NOSONAR pythonsecurity:S8707
    except (OSError, UnicodeDecodeError) as exc:
        raise _ArtefactReadError(f"could not read the public key {path}: {exc}") from exc


def _unreadable_result(pack: Mapping[str, Any], public_key_pem: str, message: str) -> OfflineVerificationResult:
    """The verifier's own unusable-input result, carrying *message*.

    A read failure is not a verification verdict, so it must not be dressed as
    one: the per-check breakdown comes from probing the verifier (with the real
    document when only the key could not be read) and the outcome is forced to
    ``unchecked``.
    """
    probe_result = verify_evidence_pack(pack, public_key_pem=public_key_pem)
    return OfflineVerificationResult(
        valid=probe_result.valid,
        manifest_ok=probe_result.manifest_ok,
        authorship_ok=probe_result.authorship_ok,
        files_ok=probe_result.files_ok,
        chain_ok=probe_result.chain_ok,
        errors=(message,),
        outcome=OUTCOME_UNCHECKED,
    )


def _build_parser() -> argparse.ArgumentParser:
    supported_versions = _LIT_2.join(sorted(SUPPORTED_PACK_VERSIONS))
    parser = argparse.ArgumentParser(
        prog="verify_evidence_pack.py",
        description=("Verify a Farna Control evidence pack offline using only the pack artefact and a pre-published Ed25519 public key."),
        epilog=(
            "Checks: (1) authorship - the Ed25519 signature over the canonical "
            "manifest verifies under --public-key and its key id matches; "
            "(2) files - every file in the signed manifest is re-hashed and its "
            "size checked, and an unlisted file is rejected; (3) audit chain - "
            "the embedded audit-events.ndjson chain is re-derived and compared "
            "against the signed summary; (4) the signed truncation descriptor "
            "is validated and cross-checked against the events file; (5) for a "
            "pack with a signed exclusion manifest, every redacted field is "
            "enumerated and present as redacted, no vocabulary field is left "
            "unredacted, excluded fields are absent, and the event count agrees "
            "with the redacted artefacts; (6) the embedded verification key "
            "matches the supplied key; "
            f"(7) format version - the signed manifest's pack_version (and the "
            f"pack envelope's, when present) must be a string in the supported set "
            f"(currently {supported_versions}); an unsupported or non-string "
            "version on a signed pack is refused as unchecked (exit 2), never verified. "
            "Exit codes: 0 verified, 1 tampered, 2 unchecked (also a usage "
            "error; includes an unsupported or non-string pack format version on "
            "a signed pack), 3 unsigned, 4 outcome not verified, 5 self-check failed (a "
            "mismatch, an unreadable or oversized checksum file, no entry for "
            "this file, or the verifier's own file could not be read), 6 self-check "
            "reported facts and compared nothing, 7 "
            "self-check could not complete. "
            "Requires only Python 3.12 or newer and the 'cryptography' package. "
            "Honest boundary: this proves authorship, per-file integrity and "
            "re-derivation of the embedded chain against the signed summary; it "
            "does not prove that the chain shows no events were omitted, nor "
            "that the recorded facts are true. "
            "Self-check: --self-check reports this verifier's own version, the "
            f"evidence-pack formats this build enforces ({supported_versions}), the path of the "
            "file it is running from, and that file's SHA-256, plus the exact "
            "by-hand command to reproduce the digest. The signed manifest's "
            "pack_version (and the pack envelope's, when present) is enforced: an "
            "unsupported or non-string version on a signed pack is refused as "
            "unchecked (exit 2), never verified. It never renders a verdict "
            "about its own integrity, and a bare --self-check compares nothing and "
            "exits 6. A supplied digest comparison (--expect-digest or "
            "--checksums) is the only pass/fail path: a mismatch exits 5, so a "
            "pipeline can pin the tool as well as the pack. "
            "--checksums <path> compares the same digest against a checksum file "
            "that must be obtained independently of the artefact (the signed "
            "release manifest or SHA256SUMS); a checksum file that travelled with "
            "the artefact proves nothing. The self-check catches corruption and a "
            "swapped file; it does NOT prove an uncompromised build. The stronger "
            "anchors are the signed release manifest, build provenance, and "
            "reading this script itself. Reproduce the digest by hand: "
            f"sha256sum {_QUOTED_FILE_PLACEHOLDER} or shasum -a 256 {_QUOTED_FILE_PLACEHOLDER} on Linux and macOS; "
            f"(Get-FileHash -LiteralPath {_QUOTED_FILE_PLACEHOLDER} -Algorithm SHA256).Hash on Windows. "
            "The path is single-quoted for each shell so a legal path containing "
            "shell metacharacters is passed through literally."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "pack",
        type=Path,
        nargs="?",
        default=None,
        help="Path to the evidence pack JSON artefact (omit when using --self-check).",
    )
    parser.add_argument(
        "--public-key",
        dest="public_key",
        type=Path,
        default=None,
        help="PEM file with the pre-published Ed25519 public key (required unless using --self-check).",
    )
    parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Emit the full per-check result as JSON instead of the human formatter.",
    )
    parser.add_argument(
        "--self-check",
        dest="self_check",
        action="store_true",
        help=(
            "Report this verifier's own version, the evidence-pack formats this build enforces "
            f"({supported_versions}), file path and SHA-256, plus the by-hand command to reproduce the digest. "
            "The signed manifest's pack_version (and the pack envelope's, when present) is enforced: an "
            "unsupported or non-string version on a signed pack is refused as unchecked (exit 2), never verified. Prints facts "
            "and instructions only; it never claims its own integrity is good. Without --expect-digest "
            "or --checksums it compares nothing and exits 6. Exits 7 if it could not complete. "
            "Mutually exclusive with a pack."
        ),
    )
    comparison = parser.add_mutually_exclusive_group()
    comparison.add_argument(
        "--expect-digest",
        dest="expect_digest",
        default=None,
        metavar="SHA256",
        help=(
            "With --self-check: exit 0 only if this file's SHA-256 equals the given digest, and 5 "
            "otherwise. Accepts an optional 'sha256:' prefix and is case-insensitive. The digest must "
            "come from an independent source (the signed release manifest). A supplied comparison "
            "(this flag or --checksums) is the only pass/fail path."
        ),
    )
    comparison.add_argument(
        "--checksums",
        dest="checksums",
        type=Path,
        default=None,
        metavar="PATH",
        help=(
            "With --self-check: compare this file's SHA-256 against a checksum file (SHA256SUMS), "
            "exiting 0 only on a match and 5 if the file cannot be read, is larger than 4 MiB, carries "
            "no entry for this file, or lists a different digest. The file must be obtained "
            "independently of the artefact (the signed release manifest or SHA256SUMS); a checksum file "
            "that travelled with the artefact proves nothing."
        ),
    )
    return parser


def _run_self_check_mode(parser: argparse.ArgumentParser, args: argparse.Namespace) -> int:
    """Run the self-check surface (never the pack path)."""
    if args.pack is not None:
        parser.error("a pack path cannot be combined with --self-check")
    if args.public_key is not None:
        parser.error("--public-key is not used with --self-check")
    if args.as_json:
        parser.error("--json is not used with --self-check")
    return run_self_check(
        expect_digest=args.expect_digest,
        checksums_path=args.checksums,
        out=sys.stdout,
    )


def _run_pack_mode(parser: argparse.ArgumentParser, args: argparse.Namespace) -> int:
    """Run the pack verification path (the original invocation)."""
    if args.expect_digest is not None or args.checksums is not None:
        parser.error("--expect-digest and --checksums are only valid with --self-check")
    missing = []
    if args.pack is None:
        missing.append("pack")
    if args.public_key is None:
        missing.append("--public-key")
    if missing:
        parser.error("the following arguments are required: " + _LIT_2.join(missing))
    return _verify_pack_and_print(args)


def _verify_pack_and_print(args: argparse.Namespace) -> int:
    """Read the pack and key, verify, print the result, and return its exit code."""
    pack_path: Path = args.pack
    public_key_path: Path = args.public_key
    try:
        document = _read_json_object(pack_path, "evidence pack")
    except _ArtefactReadError as exc:
        result = _unreadable_result({}, _LIT_0, str(exc))
    else:
        try:
            public_key_pem = _read_public_key(public_key_path)
        except _ArtefactReadError as exc:
            result = _unreadable_result(document, _LIT_0, str(exc))
        else:
            result = verify_evidence_pack(document, public_key_pem=public_key_pem)

    if args.as_json:
        sys.stdout.write(json.dumps(result.to_dict(), indent=2, sort_keys=True) + _LIT_3)
    else:
        sys.stdout.write(format_result(result) + _LIT_3)
    return exit_code_for_result(result)


def _try_write_out(stream: TextIO, text: str) -> bool:
    """Write *text* to *stream*, returning whether it succeeded (never raising)."""
    try:
        _write_out(stream, text)
    except Exception:
        return False
    return True


def _report_self_check_failure(exc: BaseException) -> None:
    """Report why the self-check could not complete, on stderr, never raising.

    The reason is printed to ``stderr`` so a broken ``stdout`` - the common reason
    the self-check could not finish - cannot swallow the report. The message is
    reconstructed defensively: a pathological exception whose ``__str__`` (or a
    non-ASCII message on a cp1252 console) fails while the report is being built or
    written must not raise, because this runs while the run is already failing. If
    even that fails, the caller still returns exit ``7`` rather than a traceback.
    """
    try:
        message = f"self-check could not complete: {type(exc).__name__}: {exc}\n"
    except Exception:
        message = "self-check could not complete\n"
    _try_write_out(sys.stderr, message)


def _flush_self_check_streams() -> None:
    """Flush the self-check output before returning, so a broken pipe surfaces now.

    The interpreter also flushes ``sys.stdout`` at shutdown, but that flush runs
    outside the ``main`` guard. A broken pipe there replaces the intended exit
    ``7`` with the interpreter's ``120``, so the flush must happen where the
    failure can be caught.
    """
    sys.stdout.flush()
    sys.stderr.flush()


def _flush_streams_quietly() -> None:
    """Flush stdout and stderr, ignoring any failure (used on the failure path).

    The failure report is written before this runs; flushing here gives a valid
    stderr its chance to reach the reader before both descriptors are redirected.
    A broken stream cannot raise out of the failure path.
    """
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(Exception):
            stream.flush()


def _neutralise_output_streams() -> None:
    """Point stdout AND stderr's descriptors at the null device (best effort).

    After a failed flush the interpreter still flushes ``sys.stdout`` and
    ``sys.stderr`` at shutdown. If either hits the same broken pipe it replaces the
    exit code with ``120``. Redirecting BOTH descriptors to the null device makes
    every shutdown flush a no-op, so the caller's exit ``7`` survives whichever
    stream broke. The null device is opened once; a descriptor already equal to it
    is left alone, and only a distinct spare descriptor is closed. Wrapped because a
    stream without a real file descriptor (an in-memory test double) has nothing to
    redirect.
    """
    try:
        devnull_fd = os.open(os.devnull, os.O_WRONLY)
    except OSError:
        return
    try:
        for stream in (sys.stdout, sys.stderr):
            try:
                fileno = stream.fileno()
            except (AttributeError, ValueError, OSError):
                continue
            if fileno == devnull_fd:
                continue
            with contextlib.suppress(OSError):
                os.dup2(devnull_fd, fileno)
    finally:
        if devnull_fd > 2:
            with contextlib.suppress(OSError):
                os.close(devnull_fd)


def main(argv: Sequence[str] | None = None) -> int:
    """Dispatch to the self-check or the pack verifier and return its exit code."""
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.self_check:
        try:
            code = _run_self_check_mode(parser, args)
            _flush_self_check_streams()
            return code
        except Exception as exc:
            # ``SystemExit`` (a usage error from ``parser.error``) is a BaseException
            # and is deliberately not caught, so usage errors keep exiting 2. Any
            # other unexpected error - including a broken output pipe that only
            # fails at the flush - is reported as exit 7: never a traceback, and
            # never the tampered-pack code 1. Flushing then neutralising BOTH
            # descriptors keeps the interpreter's shutdown flush from replacing 7
            # with 120 on either stream.
            _report_self_check_failure(exc)
            _flush_streams_quietly()
            _neutralise_output_streams()
            return EXIT_SELF_CHECK_INCOMPLETE
    return _run_pack_mode(parser, args)


if __name__ == "__main__":
    sys.exit(main())
