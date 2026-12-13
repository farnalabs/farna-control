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
* **Embedded key** - the artefact's embedded verification key, when usable, must
  fingerprint-match the supplied key.

Only ``verified`` is a positive verdict. An input the verifier cannot check (an
unknown key id, malformed/oversize input, an unusable key) reads ``unchecked``;
an artefact with no signature reads ``unsigned``; and an intact artefact whose own
signed audit chain does not declare the evidence verified reads
``outcome_not_verified``. The verifier never raises on hostile input.

Exit codes match the CLI:

* ``0`` - verified
* ``1`` - tampered (a value contradicts the signed artefact)
* ``2`` - unchecked (verification could not be completed on this input)
* ``3`` - unsigned (the artefact carries no signature)
* ``4`` - outcome not verified (intact, but its signed outcome is not verified)
* ``5`` - self-check failed: a supplied comparison did not match, the
  ``--checksums`` file could not be read (or exceeds the read ceiling), or that
  file has no entry for this verifier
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
reports, as facts only, its own version, the evidence-pack format this build is
written against, the path of the file it is running from, and that file's
SHA-256, plus the exact by-hand command to reproduce the digest. It never claims
its own integrity is good: a replaced binary would print its own reassurance, so
the command states facts and instructions only. A supplied digest comparison
(``--expect-digest`` or ``--checksums``) is the only pass/fail path, and the
value it is checked against must be obtained independently of the artefact. A
bare ``--self-check`` compares nothing and exits ``6``, so "facts printed" can
never be read as "verified". The self-check catches corruption and a swapped
file; it does **not** prove an uncompromised build - the stronger anchors are the
signed release manifest, build provenance, and reading this script itself.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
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
OUTCOME_VERIFIED = "verified"
OUTCOME_TAMPERED = "tampered"
OUTCOME_UNCHECKED = "unchecked"
OUTCOME_UNSIGNED = "unsigned"
OUTCOME_NOT_VERIFIED = "outcome_not_verified"

#: Exit codes for the outcome vocabulary, identical to the CLI.
EXIT_VERIFIED = 0
EXIT_TAMPERED = 1
EXIT_UNCHECKED = 2
EXIT_UNSIGNED = 3
EXIT_NOT_VERIFIED = 4

#: Exit code for a self-check that failed (a ``--expect-digest`` or
#: ``--checksums`` mismatch, an unreadable checksum file, or a checksum file with
#: no entry for this verifier). Deliberately distinct from the pack-verdict codes
#: 0-4 so it can never be read as ``VALID`` or as a tampered pack, and it is
#: never ``0`` so a pipeline that pins the tool cannot pass on a mismatch.
EXIT_SELF_CHECK_FAILED = 5

#: Exit code for a ``--self-check`` run that reported its facts and compared
#: nothing (neither ``--expect-digest`` nor ``--checksums`` was supplied).
#: Distinct from ``0`` because ``0`` means "a supplied comparison matched", and a
#: pipeline must never read "facts printed" as "verified".
EXIT_SELF_CHECK_NO_COMPARISON = 6

#: Exit code for a ``--self-check`` run that could not complete because an
#: unexpected error stopped it finishing (a broken output pipe, an out-of-memory
#: failure, and so on). Distinct from the pack-verdict codes 0-4 - in particular
#: never ``1``, which means a tampered pack - so a boundary failure can never be
#: misread as a verdict about a pack the self-check never inspects.
EXIT_SELF_CHECK_INCOMPLETE = 7

#: This verifier's own version string. The script never imports ``farna``, so it
#: carries the value itself rather than reading it at runtime - but a parity test
#: (``test_verify_evidence_pack_parity.py``) pins it to the product version in
#: ``backend/pyproject.toml``, so a product version bump fails that test until this
#: constant is bumped with it. That is the bump mechanism.
TOOL_VERSION = "0.4.10"

#: The evidence-pack format this verifier's checks are written against
#: (``manifest.pack_version``). ``--self-check`` reports it as a fact about this
#: build, NOT as a set of versions the verifier enforces: nothing compares a
#: pack's ``pack_version`` against it yet (enforcement is tracked as FAR-3277). A
#: parity test pins it to ``farna.core.evidence_pack.manifest.EVIDENCE_PACK_VERSION``
#: so the two can never drift apart silently.
PACK_FORMAT = "1"

#: Ceiling on the checksum file the self-check will read, so a pathologically
#: large ``--checksums`` input fails fast as ``5`` rather than exhausting memory.
_MAX_CHECKSUMS_BYTES = 4 * 1024 * 1024

#: Defensive ceiling on a single bundle file, and the equivalent base64 length.
_MAX_FILE_BYTES = 512 * 1024 * 1024
_MAX_BASE64_CHARS = (4 * _MAX_FILE_BYTES // 3) + 4

_CHAIN_FIELDS = (
    "organisation_id",
    "event_count",
    "head_hash",
    "valid",
    "first_gap_index",
    "first_tampered_id",
    "truncated",
    "scope",
    "gaps",
)

_TRUNCATION_REQUIRED_FIELDS = (
    "dropped_end",
    "dropped_event_count",
    "retained_event_count",
    "total_event_count",
    "first_retained_id",
    "first_retained_previous_hash",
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
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def decode_ndjson(data: bytes) -> list[dict[str, Any]]:
    """Decode newline-delimited JSON into a list of objects.

    Blank lines are ignored. Raises :class:`ValueError` if a line is not a JSON
    object, so a malformed events file fails the chain re-derivation loudly
    rather than silently shortening the chain.
    """
    text = data.decode("utf-8")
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
            "payload_json": payload_json,
            "request_id": request_id,
            "previous_hash": previous_hash,
            "event_id": _uuid_or_none(event_id),
            "organisation_id": _uuid_or_none(organisation_id),
            "created_at": created_at,
        },
        separators=(",", ":"),
        sort_keys=True,
        default=str,
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def _event_hash(event: Mapping[str, Any], previous_hash: str | None, organisation_id: str) -> str:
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


def _as_optional_str(value: object) -> str | None:
    if value is None:
        return None
    return str(value)


def _recompute_run_chain(events: Sequence[Mapping[str, Any]], organisation_id: str, *, truncated: bool) -> dict[str, Any]:
    expected_prev: str | None = None
    gaps = 0
    for index, event in enumerate(events):
        recorded = event.get("previous_hash")
        if index == 0:
            previous_for_hash = recorded
        elif recorded == expected_prev:
            previous_for_hash = expected_prev
        else:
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


def recompute_chain(events: Sequence[Mapping[str, Any]], organisation_id: str, *, truncated: bool = False, scope: str = "org") -> dict[str, Any]:
    """Walk *events* and re-derive the hash chain (org and run scopes)."""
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

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid": self.valid,
            "outcome": self.outcome,
            "manifest_ok": self.manifest_ok,
            "authorship_ok": self.authorship_ok,
            "files_ok": self.files_ok,
            "chain_ok": self.chain_ok,
            "errors": list(self.errors),
        }


@dataclass(frozen=True)
class _CheckOutcome:
    """A check's result, split into 'passed', 'contradiction' and 'could not check'."""

    ok: bool
    tampered: bool
    unavailable: bool


# ---------------------------------------------------------------------------
# Verification
# ---------------------------------------------------------------------------


def verify_evidence_pack(pack: Mapping[str, Any], *, public_key_pem: str) -> OfflineVerificationResult:
    """Verify *pack* against the pre-published *public_key_pem*. Never raises."""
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
    files = pack.get("files")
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

    authorship_ok = check_authorship(manifest, signature, public_key_pem, errors)
    files_check = _check_files(manifest, files, errors)
    chain_check = _check_chain(manifest, files, errors)
    check_embedded_key(pack, public_key_pem, errors)

    outcome = _classify_outcome(
        pack,
        signature=signature,
        manifest=manifest,
        files=files,
        public_key_pem=public_key_pem,
        manifest_ok=manifest_ok,
        authorship_ok=authorship_ok,
        files_check=files_check,
        chain_check=chain_check,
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
    )


def _classify_outcome(
    pack: Mapping[str, Any],
    *,
    signature: Mapping[str, Any],
    manifest: Mapping[str, Any],
    files: Mapping[str, Any],
    public_key_pem: str,
    manifest_ok: bool,
    authorship_ok: bool,
    files_check: _CheckOutcome,
    chain_check: _CheckOutcome,
    errors: list[str],
) -> str:
    """Map the check results onto the outcome vocabulary (never over-claims)."""
    if not _has_signature_value(pack):
        return OUTCOME_UNSIGNED
    if not _can_verify(pack, signature, manifest, files, public_key_pem):
        return OUTCOME_UNCHECKED
    if not manifest_ok:
        return OUTCOME_UNCHECKED
    if not authorship_ok or files_check.tampered or chain_check.tampered:
        return OUTCOME_TAMPERED
    if files_check.unavailable or chain_check.unavailable:
        return OUTCOME_UNCHECKED
    if files_check.ok and chain_check.ok and not errors:
        return OUTCOME_VERIFIED if _chain_declares_valid(manifest) else OUTCOME_NOT_VERIFIED
    return OUTCOME_TAMPERED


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
    chain = manifest.get("audit_chain")
    return isinstance(chain, Mapping) and chain.get("valid") is True


def _validate_manifest(manifest: Mapping[str, Any]) -> list[str]:
    """Structural validation of the signed manifest (fail closed on shape)."""
    errors: list[str] = []
    required = (
        "pack_version",
        "organisation_id",
        "exporter_identity",
        "created_at",
        "run_ids",
        "audit_events_file",
        "files",
        "audit_chain",
    )
    errors.extend(f"manifest is missing required field {key!r}" for key in required if key not in manifest)
    if "files" in manifest and not isinstance(manifest.get("files"), list):
        errors.append("manifest 'files' must be a list")
    if "audit_chain" in manifest and not isinstance(manifest.get("audit_chain"), Mapping):
        errors.append("manifest 'audit_chain' must be an object")
    chain = manifest.get("audit_chain")
    if isinstance(chain, Mapping):
        required_chain_fields = tuple(field for field in _CHAIN_FIELDS if field not in {"scope", "gaps"})
        errors.extend(f"manifest audit_chain is missing {field!r}" for field in required_chain_fields if field not in chain)
    errors.extend(_truncation_errors(manifest))
    entries = manifest.get("files")
    if isinstance(entries, list):
        errors.extend(_file_entry_errors(entries))
        errors.extend(_run_record_pointer_errors(manifest.get("run_record_file"), entries))
    return errors


def _declares_truncated(chain: Any) -> bool:
    return isinstance(chain, Mapping) and chain.get("truncated") is True


def _truncation_errors(manifest: Mapping[str, Any]) -> list[str]:
    """Validate the optional truncation descriptor against the chain claim."""
    chain = manifest.get("audit_chain")
    truncated = _declares_truncated(chain)
    truncation = manifest.get("truncation")
    if truncation is None:
        if truncated:
            return ["manifest declares a truncated audit chain but carries no 'truncation' descriptor"]
        return []
    if not isinstance(truncation, Mapping):
        return ["manifest 'truncation' must be an object"]
    if not truncated:
        return ["manifest carries a 'truncation' descriptor but its audit chain is not truncated"]
    errors = [f"manifest 'truncation' is missing {field!r}" for field in _TRUNCATION_REQUIRED_FIELDS if field not in truncation]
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
    if truncation.get("dropped_end") not in _DROPPED_END_VALUES:
        errors.append("manifest 'truncation.dropped_end' must be 'oldest' or 'mixed'")
    dropped = _as_count(truncation.get("dropped_event_count"))
    retained = _as_count(truncation.get("retained_event_count"))
    total = _as_count(truncation.get("total_event_count"))
    pinned = _as_count(truncation.get("pinned_event_count"))
    if dropped is None or retained is None or total is None or pinned is None:
        errors.append("manifest 'truncation' counts must be non-negative integers")
        return errors
    if dropped < 1:
        errors.append("manifest 'truncation.dropped_event_count' must be at least 1")
    if retained < 1:
        errors.append("manifest 'truncation.retained_event_count' must be at least 1")
    if dropped + retained != total:
        errors.append("manifest 'truncation' counts do not reconcile")
    if pinned > retained:
        errors.append("manifest 'truncation.pinned_event_count' exceeds the retained event count")
    if not isinstance(truncation.get("first_retained_id"), str):
        errors.append("manifest 'truncation.first_retained_id' must name the first retained event")
    anchor = truncation.get("first_retained_previous_hash")
    if anchor is not None and not isinstance(anchor, str):
        errors.append("manifest 'truncation.first_retained_previous_hash' must be a string or null")
    if dropped >= 1 and truncation.get("dropped_end") == _DROPPED_END_OLDEST and anchor is None:
        errors.append("manifest 'truncation' claims an oldest-prefix drop but retains an event with no recorded predecessor")
    return errors


def _run_record_pointer_errors(run_record_file: Any, entries: list[Any]) -> list[str]:
    """Validate the optional ``run_record_file`` pointer."""
    if run_record_file is None:
        return []
    if not isinstance(run_record_file, str):
        return ["manifest 'run_record_file' must be a string"]
    listed = {entry.get("path") for entry in entries if isinstance(entry, Mapping)}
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
        if not all(isinstance(entry.get(field), str) for field in ("path", "sha256")):
            errors.append("manifest file entries need string 'path' and 'sha256'")
        size = entry.get("size")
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
    signature_value = signature.get("value")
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
    events_path = manifest.get("audit_events_file")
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

    chain = manifest.get("audit_chain")
    if not isinstance(chain, Mapping):
        return _CheckOutcome(ok=False, tampered=False, unavailable=True)
    scope = chain.get("scope", "org")
    signed_chain = dict(chain)
    signed_chain.setdefault("scope", "org")
    signed_chain.setdefault("gaps", 0)
    recomputed = recompute_chain(
        events,
        str(manifest.get("organisation_id")),
        truncated=_declares_truncated(chain),
        scope=scope if isinstance(scope, str) else "org",
    )
    mismatches = [field for field in _CHAIN_FIELDS if recomputed.get(field) != signed_chain.get(field)]
    if mismatches:
        errors.append("re-derived audit chain disagrees with the signed manifest on: " + ", ".join(mismatches))
        return _CheckOutcome(ok=False, tampered=True, unavailable=False)
    anchor_errors = _truncation_anchor_errors(manifest, events)
    if anchor_errors:
        errors.extend(anchor_errors)
        return _CheckOutcome(ok=False, tampered=True, unavailable=False)
    return _CheckOutcome(ok=True, tampered=False, unavailable=False)


def _truncation_anchor_errors(manifest: Mapping[str, Any], events: list[dict[str, Any]]) -> list[str]:
    """Cross-check the signed truncation descriptor for consistency with the events."""
    truncation = manifest.get("truncation")
    if not isinstance(truncation, Mapping):
        return []
    errors: list[str] = []
    if truncation.get("retained_event_count") != len(events):
        errors.append("manifest 'truncation.retained_event_count' does not match the events file")
    first: Mapping[str, Any] = events[0] if events else {}
    if first.get("id") != truncation.get("first_retained_id"):
        errors.append("manifest 'truncation.first_retained_id' does not name the first exported event")
    if first.get("previous_hash") != truncation.get("first_retained_previous_hash"):
        errors.append("manifest 'truncation.first_retained_previous_hash' does not match the first exported event's predecessor")
    return errors


def _expected_files(manifest: Mapping[str, Any]) -> dict[str, tuple[str, int]] | None:
    entries = manifest.get("files")
    if not isinstance(entries, list):
        return None
    expected: dict[str, tuple[str, int]] = {}
    for entry in entries:
        if not isinstance(entry, Mapping):
            return None
        path = entry.get("path")
        digest = entry.get("sha256")
        size = entry.get("size")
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
    value = signature.get("value")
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
    entries = manifest.get("files")
    if not isinstance(entries, list):
        return False
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        size = entry.get("size")
        if isinstance(size, int) and not isinstance(size, bool) and size > _MAX_FILE_BYTES:
            return True
        path = entry.get("path")
        if isinstance(path, str) and isinstance(files, Mapping) and _blob_oversize(files, path):
            return True
    return False


# ---------------------------------------------------------------------------
# Self-check (facts and instructions only - never a verdict about this file)
# ---------------------------------------------------------------------------


def _reconfigure_stdout_for_self_check(out: TextIO) -> None:
    """Reconfigure *out* to UTF-8 with a lossless error handler, when it supports it.

    The self-check prints the verifier's own absolute path and the by-hand
    commands that name it. On a stream whose codec cannot represent that path (a
    cp1252 console, a legacy redirect) the default strict handler would raise
    :class:`UnicodeEncodeError` mid-print and escape as a traceback. Reconfiguring
    to UTF-8 makes the path and the commands exact, and ``errors="backslashreplace"``
    means even an unencodable code point is written as an unambiguous escape rather
    than silently replaced with ``?`` - so a redirected file is always correct.

    A stream without ``reconfigure`` (an in-memory test double) is left alone; the
    writer then degrades visibly rather than raising. This is a best-effort step:
    a stream that refuses reconfiguration keeps its own codec.
    """
    if not hasattr(out, "reconfigure"):
        return
    try:
        out.reconfigure(encoding="utf-8", errors="backslashreplace")
    except (ValueError, OSError, AttributeError):
        # Already detached, or a wrapper that exposes the method without
        # supporting it. The writer's last-resort path still prevents a traceback.
        return


#: Printed when the last-resort degrade path had to replace a character, so a
#: reader is told the display may not match the real path byte-for-byte.
_LOSSY_NOTICE = "[notice] the display may be lossy: some characters could not be encoded and were replaced\n"


def _write_lossy(out: TextIO, text: str) -> None:
    """Last-resort write for a stream that could not be reconfigured.

    Only reached when a stream without ``reconfigure`` raised
    :class:`UnicodeEncodeError`. Every character the stream's codec cannot encode
    is replaced (encode-side ``errors="replace"`` yields ``?``, which every codec
    can represent), and if anything was replaced a visible notice is printed so the
    output is never silently corrupted. The fallback encoding is UTF-8 when the
    stream exposes none. If even the ASCII backslash-escaped form cannot be
    written, the failure propagates to the ``main`` boundary, which reports it as
    exit ``7`` rather than a traceback.
    """
    encoding = getattr(out, "encoding", None) or "utf-8"
    try:
        degraded = text.encode(encoding, errors="replace").decode(encoding, errors="replace")
    except (LookupError, UnicodeError):
        degraded = text.encode("ascii", errors="backslashreplace").decode("ascii")
    out.write(degraded)
    if degraded != text:
        out.write(_LOSSY_NOTICE)


def _write_out(out: TextIO, text: str) -> None:
    """Write *text* to *out*, degrading unencodable characters instead of raising.

    A path (or a BOM) that the output stream's codec cannot represent would
    otherwise raise :class:`UnicodeEncodeError` and, in the self-check, escape
    ``main`` as a traceback. This is only used by the self-check output; the pack
    path writes directly, exactly as it always has, so machine-readable output is
    never altered.
    """
    try:
        out.write(text)
    except UnicodeEncodeError:
        _write_lossy(out, text)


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
    if text[: len("sha256:")].lower() == "sha256:":
        text = text[len("sha256:") :]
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


def self_check_facts(path: Path, digest: str) -> str:
    """Render the self-check facts and the by-hand reproduction command.

    Facts only: no ``OK``, no ``valid``, no tick. The by-hand commands reproduce
    the digest without running this code at all.
    """
    lines = [
        "verify_evidence_pack.py self-check",
        "",
        f"tool version:          {TOOL_VERSION}",
        f"pack format:           {PACK_FORMAT} (targeted, not enforced)",
        f"file:                  {path}",
        f"sha256:                {digest}",
        "",
        "Reproduce the digest by hand (compare it to the sha256 line above):",
        f'  Linux:   sha256sum "{path}"',
        f'  macOS:   shasum -a 256 "{path}"',
        f'  Windows: Get-FileHash -Algorithm SHA256 "{path}"',
        f'  Windows: certutil -hashfile "{path}" SHA256',
        "",
        "This catches corruption and a swapped file. It does NOT prove an",
        "uncompromised build. The stronger anchors are the signed release manifest,",
        "build provenance, and reading this script itself.",
    ]
    return "\n".join(lines) + "\n"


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
        text = checksums_path.read_text(encoding="utf-8-sig")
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
    matched. A bare run compares nothing and returns ``6``, so "facts printed" can
    never be read as "verified". A failed comparison - a mismatch, an unreadable
    checksum file, an oversized checksum file, or a checksum file with no entry for
    this file - returns ``5``. This function never returns ``1``; an unexpected
    error it raises is caught at the ``main`` boundary and reported as ``7``.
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
    _write_out(out, "comparison:            none - supply --expect-digest or --checksums to compare\n")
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
        OUTCOME_VERIFIED: ("verified", "the pack is intact and its evidence is verified"),
        OUTCOME_TAMPERED: ("tampered", "a value contradicts the signed manifest"),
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
    lines.extend(f"  error: {message}" for message in result.errors)
    return "\n".join(lines)


class _ArtefactReadError(Exception):
    """A read failure that must read as "could not check", not "tampered"."""


def _read_json_object(path: Path, label: str) -> dict[str, Any]:
    # ``path`` is the pack path the operator supplies when running this offline
    # verifier on their own machine (a CLI argument), so Sonar's S8707
    # path-traversal taint flow is a false positive: a caller who can pass the
    # argument can already read that path directly. Same convention as
    # ``scripts/provider_contract_probe_report.py``.
    try:
        document = json.loads(path.read_text(encoding="utf-8"))  # NOSONAR pythonsecurity:S8707
    except (OSError, ValueError, RecursionError) as exc:
        # ``ValueError`` covers a malformed document and a value Python's JSON
        # decoder refuses (a >4300-digit integer exceeds the int-string limit);
        # ``RecursionError`` covers a pathologically nested document. Both are a
        # read failure ("could not check"), never a traceback.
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
        return path.read_text(encoding="utf-8")  # NOSONAR pythonsecurity:S8707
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
            "is validated and cross-checked against the events file; (5) the "
            "embedded verification key matches the supplied key. "
            "Exit codes: 0 verified, 1 tampered, 2 unchecked (also a usage "
            "error), 3 unsigned, 4 outcome not verified, 5 self-check failed (a "
            "mismatch, an unreadable or oversized checksum file, or no entry for "
            "this file), 6 self-check reported facts and compared nothing, 7 "
            "self-check could not complete. "
            "Requires only Python 3.12 or newer and the 'cryptography' package. "
            "Honest boundary: this proves authorship, per-file integrity and "
            "re-derivation of the embedded chain against the signed summary; it "
            "does not prove that the chain shows no events were omitted, nor "
            "that the recorded facts are true. "
            "Self-check: --self-check reports this verifier's own version, the "
            "evidence-pack format this build is written against, the path of the "
            "file it is running from, and that file's SHA-256, plus the exact "
            "by-hand command to reproduce the digest. It never renders a verdict "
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
            'sha256sum "<file>" or shasum -a 256 "<file>" on Linux and macOS; '
            'Get-FileHash -Algorithm SHA256 "<file>" or certutil -hashfile "<file>" '
            "SHA256 on Windows."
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
            "Report this verifier's own version, the pack format this build is written against, file path and SHA-256, plus the by-hand command to reproduce the digest. Prints facts and instructions only; it never claims its own integrity is good. Without --expect-digest or --checksums it compares nothing and exits 6. Exits 7 if it could not complete. Mutually exclusive with a pack."
        ),
    )
    comparison = parser.add_mutually_exclusive_group()
    comparison.add_argument(
        "--expect-digest",
        dest="expect_digest",
        default=None,
        metavar="SHA256",
        help=(
            "With --self-check: exit 0 only if this file's SHA-256 equals the given digest, and 5 otherwise. Accepts an optional 'sha256:' prefix and is case-insensitive. The digest must come from an independent source (the signed release manifest). A supplied comparison (this flag or --checksums) is the only pass/fail path."
        ),
    )
    comparison.add_argument(
        "--checksums",
        dest="checksums",
        type=Path,
        default=None,
        metavar="PATH",
        help=(
            "With --self-check: compare this file's SHA-256 against a checksum file (SHA256SUMS), exiting 0 only on a match and 5 if the file cannot be read, is larger than 4 MiB, carries no entry for this file, or lists a different digest. The file must be obtained independently of the artefact (the signed release manifest or SHA256SUMS); a checksum file that travelled with the artefact proves nothing."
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
        parser.error("the following arguments are required: " + ", ".join(missing))
    return _verify_pack_and_print(args)


def _verify_pack_and_print(args: argparse.Namespace) -> int:
    """Read the pack and key, verify, print the result, and return its exit code."""
    pack_path: Path = args.pack
    public_key_path: Path = args.public_key
    try:
        document = _read_json_object(pack_path, "evidence pack")
    except _ArtefactReadError as exc:
        result = _unreadable_result({}, "", str(exc))
    else:
        try:
            public_key_pem = _read_public_key(public_key_path)
        except _ArtefactReadError as exc:
            result = _unreadable_result(document, "", str(exc))
        else:
            result = verify_evidence_pack(document, public_key_pem=public_key_pem)

    if args.as_json:
        sys.stdout.write(json.dumps(result.to_dict(), indent=2, sort_keys=True) + "\n")
    else:
        sys.stdout.write(format_result(result) + "\n")
    return exit_code_for_result(result)


def _try_write_out(stream: TextIO, text: str) -> bool:
    """Write *text* to *stream*, returning whether it succeeded (never raising)."""
    try:
        _write_out(stream, text)
    except Exception:
        return False
    return True


def _report_self_check_failure(exc: BaseException) -> None:
    """Report why the self-check could not complete, without letting the report raise.

    The reason is printed through the safe writer so a boundary failure is never
    silent. If that write fails (the same broken pipe that stopped the
    self-check), the report falls back to ``stderr``; if both fail, the caller still
    returns exit ``7`` rather than a traceback.
    """
    message = f"self-check could not complete: {type(exc).__name__}: {exc}\n"
    if _try_write_out(sys.stdout, message):
        return
    _try_write_out(sys.stderr, message)


def main(argv: Sequence[str] | None = None) -> int:
    """Dispatch to the self-check or the pack verifier and return its exit code."""
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.self_check:
        _reconfigure_stdout_for_self_check(sys.stdout)
        try:
            return _run_self_check_mode(parser, args)
        except Exception as exc:
            # ``SystemExit`` (a usage error from ``parser.error``) is a BaseException
            # and is deliberately not caught, so usage errors keep exiting 2. Any
            # other unexpected error is reported as exit 7 - never a traceback, and
            # never the tampered-pack code 1.
            _report_self_check_failure(exc)
            return EXIT_SELF_CHECK_INCOMPLETE
    return _run_pack_mode(parser, args)


if __name__ == "__main__":
    sys.exit(main())
