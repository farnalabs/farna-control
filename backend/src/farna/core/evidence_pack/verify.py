"""Offline verification of an evidence pack (FAR-1697).

``verify_evidence_pack`` is given ONLY (a) the artefact — the pack dict as
published, including its file bytes — and (b) the pre-published public
verification key. With no Farnalabs service, no login and no database it:

1. verifies the Ed25519 signature over the canonical manifest (authorship);
2. re-derives the SHA-256 of every file and checks it against the signed list;
3. re-derives the audit chain from the embedded events and checks it against
   the signed chain result;
4. enforces the pack format version: the signed manifest's ``pack_version`` (and
   the pack envelope's, when present) must be a string in the supported set
   (currently ``1``); a non-string or unsupported version is refused, never
   coerced or attempted.

Any mismatch fails the whole pack. The verifier never trusts a value it can
recompute, and never raises on malformed input — a hostile artefact is a
``valid=False`` result, not a crash.

Every result also carries an explicit ``outcome`` (FAR-2813). Only
``OUTCOME_VERIFIED`` is a positive verdict; an input the verifier cannot check
(an unknown key id, malformed or oversize input, an unusable key, an unsupported
or non-string pack format version on a signed pack) reads ``OUTCOME_UNCHECKED``
and an artefact with no signature value (no signature block, or a ``value`` that
is not a non-empty string) reads ``OUTCOME_UNSIGNED`` (even when its format
version is unsupported) — never ``OUTCOME_VERIFIED``. A well-formed,
correctly signed pack whose own signed audit-chain outcome is not valid reads
``OUTCOME_NOT_VERIFIED``: its integrity is intact but the evidence it carries is
not a verified one, so it must not be shown as green.
"""

from __future__ import annotations

import base64
import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from farna.core.crypto import verify as _ed25519_verify
from farna.core.evidence_pack.canonical import canonical_json_bytes, decode_ndjson
from farna.core.evidence_pack.chain import recompute_chain
from farna.core.evidence_pack.manifest import SUPPORTED_PACK_VERSIONS, sha256_hex
from farna.core.evidence_pack.signing import key_fingerprint
from farna.core.evidence_pack.truncation import DROPPED_END_OLDEST, DROPPED_END_VALUES
from farna.core.redaction_vocabulary import PACK_EXCLUDED_FIELDS, PACK_NEVER_EXPORTED_FIELDS, PACK_STRUCTURAL_REDACTED_KEYS, REDACTION_CLASS_FIELDS

__all__ = [
    "EXCLUSION_MANIFEST_NOTE",
    "OUTCOME_NOT_VERIFIED",
    "OUTCOME_TAMPERED",
    "OUTCOME_UNCHECKED",
    "OUTCOME_UNSIGNED",
    "OUTCOME_VERIFIED",
    "OfflineVerificationResult",
    "check_authorship",
    "check_embedded_key",
    "verify_evidence_pack",
]

#: The outcome vocabulary (FAR-2813), mirroring the discipline an evidence
#: verifier must keep. ``verified`` is the ONLY positive verdict; every
#: inability to complete a check reads ``unchecked`` or ``unsigned`` rather than
#: being reported as verified.
OUTCOME_VERIFIED = "verified"
OUTCOME_TAMPERED = "tampered"
OUTCOME_UNCHECKED = "unchecked"
OUTCOME_UNSIGNED = "unsigned"
OUTCOME_NOT_VERIFIED = "outcome_not_verified"

#: Defensive ceiling on a single bundle file. The export path bounds a pack to
#: 10,000 audit events, so a genuinely larger blob is far outside anything a
#: legitimate pack carries; refusing to decode it keeps a hostile artefact from
#: driving unbounded memory use and reads ``unchecked`` (never ``verified``).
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

#: Fields the signed truncation descriptor must carry (FAR-3161). A pack whose
#: audit chain claims truncation must state what was dropped and the anchor the
#: retained segment is verified from — a truncated pack cannot be signed as if
#: nothing was lost.
EXCLUSION_MANIFEST_NOTE = "This pack is derived from redacted artefacts; completeness is limited to the signed exclusion manifest."
_REDACTED_SENTINEL = "[REDACTED]"
_REDACTED_FIELD_VOCABULARY: frozenset[str] = frozenset({"exporter_identity"}) | PACK_STRUCTURAL_REDACTED_KEYS | frozenset().union(*REDACTION_CLASS_FIELDS.values())

_EXCLUSION_REQUIRED_FIELDS = ("version", "redacted_fields", "excluded_fields", "redacted_event_count", "note")

_TRUNCATION_REQUIRED_FIELDS = (
    "dropped_end",
    "dropped_event_count",
    "retained_event_count",
    "total_event_count",
    "first_retained_id",
    "first_retained_previous_hash",
    "pinned_event_count",
)


@dataclass(frozen=True)
class OfflineVerificationResult:
    """The outcome of an offline verification, broken out by check.

    ``valid`` is true for exactly one outcome — ``OUTCOME_VERIFIED``. The
    ``outcome`` distinguishes a positive verdict from the ways verification can
    fail to be positive: a real contradiction (``tampered``), an input the
    verifier could not check (``unchecked``), data with no signature
    (``unsigned``), or an intact artefact whose own declared outcome is not a
    verified one (``outcome_not_verified``).
    """

    valid: bool
    manifest_ok: bool
    authorship_ok: bool
    files_ok: bool
    chain_ok: bool
    errors: tuple[str, ...]
    outcome: str
    redaction: Mapping[str, Any] | None = None
    exclusion_manifest: Mapping[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "valid": self.valid,
            "outcome": self.outcome,
            "manifest_ok": self.manifest_ok,
            "authorship_ok": self.authorship_ok,
            "files_ok": self.files_ok,
            "chain_ok": self.chain_ok,
            "errors": list(self.errors),
        }
        # Only a redacted pack carries a ``redaction`` key in its JSON: an
        # unredacted pack's serialised form stays byte-identical to before
        # redaction support, preserving the standalone parity fixtures.
        if self.redaction is not None:
            payload["redaction"] = self.redaction
        if self.exclusion_manifest is not None:
            payload["exclusion_manifest"] = self.exclusion_manifest
        return payload


_NESTING_UNCHECKED_ERROR = "verification could not be completed: the artefact nesting exceeds the supported depth"


def verify_evidence_pack(pack: Mapping[str, Any], *, public_key_pem: str) -> OfflineVerificationResult:
    """Verify *pack* against the pre-published *public_key_pem*.

    Never raises: malformed or hostile input yields ``valid=False`` with the
    reason(s) in ``errors`` and a fail-closed ``outcome`` — never
    ``OUTCOME_VERIFIED``. A pathologically nested artefact that exhausts the
    recursive walkers reads ``unchecked``, never a traceback.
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
        # The type says Mapping, but a hostile caller can pass anything and the
        # never-raise contract must hold for it too.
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
        # A missing/unusable signature is 'unsigned'; any other missing section
        # means verification could not be carried out at all ('unchecked').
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
        redaction=_redaction_descriptor(manifest) if authorship_ok else None,
        exclusion_manifest=_exclusion_manifest_descriptor(manifest) if authorship_ok else None,
    )


def _exclusion_manifest_descriptor(manifest: Mapping[str, Any]) -> dict[str, Any] | None:
    """The signed exclusion inventory, surfaced only after authorship verifies."""
    exclusion = manifest.get("exclusion_manifest")
    return dict(exclusion) if isinstance(exclusion, Mapping) else None


def _redaction_descriptor(manifest: Mapping[str, Any]) -> dict[str, Any] | None:
    """The pack's signed ``redaction`` descriptor, when it carries one.

    Returned as a plain dict (or ``None`` for an unredacted pack) so a caller —
    the CLI, a UI — can surface that the pack was redacted and that its chain is
    an integrity check over the redacted event set, not a linkage proof to the
    unredacted source. Does not affect any verification outcome.
    """
    redaction = manifest.get("redaction")
    return dict(redaction) if isinstance(redaction, Mapping) else None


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

    A provable contradiction (a signature that did not verify, a present file
    whose digest differs, an unlisted file, a recomputed chain that disagrees)
    reads ``tampered``. A check that could not be completed because content was
    absent, malformed or oversize reads ``unchecked`` — unavailability is never
    upgraded to a tampering accusation, and never to ``verified``.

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
    if not authorship_ok or files_check.tampered or chain_check.tampered or exclusion_check.tampered:
        return OUTCOME_TAMPERED
    if files_check.unavailable or chain_check.unavailable or exclusion_check.unavailable:
        return OUTCOME_UNCHECKED
    if files_check.ok and chain_check.ok and exclusion_check.ok and not errors:
        return OUTCOME_VERIFIED if _chain_declares_valid(manifest) else OUTCOME_NOT_VERIFIED
    return OUTCOME_TAMPERED


def _can_verify(
    pack: Mapping[str, Any],
    signature: Mapping[str, Any],
    manifest: Mapping[str, Any],
    files: Mapping[str, Any],
    public_key_pem: str,
) -> bool:
    """Whether verification could actually be carried out on this artefact.

    False means the input (or the supplied key) is unusable, unsupported,
    oversized or unidentifiable — an ``unchecked`` outcome, never a tampering
    claim.
    """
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
    """Whether the signed manifest itself records an intact audit chain."""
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
    errors.extend(_pack_version_errors(manifest))
    if "files" in manifest and not isinstance(manifest.get("files"), list):
        errors.append("manifest 'files' must be a list")
    if "audit_chain" in manifest and not isinstance(manifest.get("audit_chain"), Mapping):
        errors.append("manifest 'audit_chain' must be an object")
    redaction = manifest.get("redaction")
    if redaction is not None and not isinstance(redaction, Mapping):
        errors.append("manifest 'redaction' must be an object")
    exclusion = manifest.get("exclusion_manifest")
    if exclusion is not None:
        errors.extend(_exclusion_manifest_errors(exclusion))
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


def _is_string_list(value: Any) -> bool:
    """Whether *value* is a list whose every item is a string (hashable-safe)."""
    return isinstance(value, list) and not any(not isinstance(item, str) for item in value)


def _exclusion_manifest_errors(exclusion: Any) -> list[str]:
    """Validate the signed exclusion inventory without over-claiming.

    Type-checks the list fields BEFORE any set operation so a hostile manifest
    carrying an object or array item cannot raise ``TypeError`` (unhashable)
    and escape as a crash: it is a manifest shape error and therefore an
    ``unchecked`` outcome, never a traceback.
    """
    if not isinstance(exclusion, Mapping):
        return ["manifest 'exclusion_manifest' must be an object"]
    errors = [f"manifest 'exclusion_manifest' is missing {field!r}" for field in _EXCLUSION_REQUIRED_FIELDS if field not in exclusion]
    if exclusion.get("version") != "1":
        errors.append("manifest 'exclusion_manifest.version' must be '1'")
    for field in ("redacted_fields", "excluded_fields"):
        value = exclusion.get(field)
        if field in exclusion and not _is_string_list(value):
            errors.append(f"manifest 'exclusion_manifest.{field}' must be a list of strings")
    redacted = exclusion.get("redacted_fields")
    excluded = exclusion.get("excluded_fields")
    if isinstance(redacted, list) and isinstance(excluded, list) and _is_string_list(redacted) and _is_string_list(excluded):
        redacted_strings = [item for item in redacted if isinstance(item, str)]
        excluded_strings = [item for item in excluded if isinstance(item, str)]
        overlap = sorted(set(redacted_strings) & set(excluded_strings))
        if overlap:
            errors.append("manifest 'exclusion_manifest' redacted and excluded fields overlap: " + ", ".join(overlap))
    count = exclusion.get("redacted_event_count")
    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
        errors.append("manifest 'exclusion_manifest.redacted_event_count' must be a non-negative integer")
    if exclusion.get("note") != EXCLUSION_MANIFEST_NOTE:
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
    if "pack_version" not in container:
        return []
    version = container.get("pack_version")
    if isinstance(version, str) and version in SUPPORTED_PACK_VERSIONS:
        return []
    supported = ", ".join(sorted(SUPPORTED_PACK_VERSIONS))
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
    """Whether a manifest ``audit_chain`` strictly declares truncation.

    One predicate is used everywhere a truncation is inferred, so a truthy
    non-``True`` value cannot satisfy one site (``bool(...)``) while failing the
    other (``is True``) and slip past the descriptor requirement.
    """
    return isinstance(chain, Mapping) and chain.get("truncated") is True


def _truncation_errors(manifest: Mapping[str, Any]) -> list[str]:
    """Validate the optional truncation descriptor against the chain claim.

    A truncated chain MUST carry the descriptor (FAR-3161): silently dropping
    events without saying so is exactly what this rules out. A descriptor on a
    non-truncated chain is the reverse inconsistency and is rejected too.
    """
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
    """*value* as a non-negative integer, or ``None`` when it is not one."""
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def _truncation_value_errors(truncation: Mapping[str, Any]) -> list[str]:
    """Value-check a truncation descriptor whose required fields are present."""
    errors: list[str] = []
    if truncation.get("dropped_end") not in DROPPED_END_VALUES:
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
    if dropped >= 1 and truncation.get("dropped_end") == DROPPED_END_OLDEST and anchor is None:
        # A clean oldest-prefix drop necessarily dropped the run's genesis event,
        # so the first retained event must have a recorded predecessor. A null
        # anchor here means the pack kept the genesis event and dropped NEWER
        # events, which is a mixed drop and cannot be labelled "oldest".
        errors.append("manifest 'truncation' claims an oldest-prefix drop but retains an event with no recorded predecessor")
    return errors


def _run_record_pointer_errors(run_record_file: Any, entries: list[Any]) -> list[str]:
    """Validate the optional ``run_record_file`` pointer (FAR-2814).

    Absent is valid (a pack may carry only the audit chain). When present it
    must be a string AND name a path in the signed file list — otherwise the
    pointer would claim a record the manifest does not actually cover.
    """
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
    """Verify the Ed25519 signature over the canonical *manifest* (shared helper).

    Public because the release-evidence manifest verifies authorship with the
    same rule; it imports this rather than carrying a second copy that can drift
    (FAR-2936).
    """
    if signature.get("algorithm") != "ed25519":
        errors.append("signature block does not declare the ed25519 algorithm")
        return False
    signature_value = signature.get("value")
    if not isinstance(signature_value, str) or not signature_value:
        errors.append("signature block carries no signature value")
        return False
    key_identity_error = _key_identity_error(signature, public_key_pem)
    if key_identity_error is not None:
        # An unknown key id (or unusable supplied key) means authorship cannot
        # be confirmed — refuse rather than trust a signature we cannot tie to
        # the published key.
        errors.append(key_identity_error)
        return False
    try:
        payload = canonical_json_bytes(manifest)
    except (TypeError, ValueError) as exc:
        errors.append(f"manifest cannot be canonicalised for verification: {exc}")
        return False
    if not _ed25519_verify(public_key_pem, payload, signature_value):
        errors.append("manifest signature did not verify under the supplied public key")
        return False
    return True


@dataclass(frozen=True)
class _CheckOutcome:
    """A check's result, split into 'passed', 'contradiction' and 'could not check'.

    ``tampered`` means a present value contradicts the signed manifest;
    ``unavailable`` means the value needed for the check was absent, malformed
    or oversize. The distinction is what keeps an unavailability from being
    reported as tampering (or as a pass).
    """

    ok: bool
    tampered: bool
    unavailable: bool


def _check_files(manifest: Mapping[str, Any], files: Mapping[str, Any], errors: list[str]) -> _CheckOutcome:
    expected = _expected_files(manifest)
    if expected is None:
        # The manifest file list is malformed; a shape error, not a content one.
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


def _collect_sentinel_fields(node: Any, fields: set[str], *, provenance: bool = False) -> None:
    """Collect redaction-vocabulary field names whose values are the sentinel.

    A ``field_provenance`` entry's ``value`` is walked too: the exporter redacts
    nested vocabulary keys inside it, so the verifier must see them as redacted
    (and must not miss a nested plaintext key).
    """
    if isinstance(node, Mapping):
        for key, item in node.items():
            if provenance and key == "field_provenance" and isinstance(item, list):
                for entry in item:
                    if not isinstance(entry, Mapping):
                        continue
                    entry_value = entry.get("value")
                    if entry_value == _REDACTED_SENTINEL:
                        field_name = entry.get("field")
                        if isinstance(field_name, str):
                            key_name = field_name.rsplit(".", 1)[-1]
                            if key_name in _REDACTED_FIELD_VOCABULARY:
                                fields.add(key_name)
                    elif isinstance(entry_value, (Mapping, list)):
                        _collect_sentinel_fields(entry_value, fields, provenance=provenance)
                continue
            if item == _REDACTED_SENTINEL and key in _REDACTED_FIELD_VOCABULARY:
                fields.add(key)
            else:
                _collect_sentinel_fields(item, fields, provenance=provenance)
    elif isinstance(node, list):
        for item in node:
            _collect_sentinel_fields(item, fields, provenance=provenance)


def _collect_unredacted_fields(node: Any, fields: set[str], *, provenance: bool = False) -> None:
    """Collect redaction-vocabulary field names whose values are NOT the sentinel.

    A ``field_provenance`` entry's ``value`` is walked too, so a nested
    vocabulary key left in plaintext inside a provenance value is reported.
    """
    if isinstance(node, Mapping):
        for key, item in node.items():
            if provenance and key == "field_provenance" and isinstance(item, list):
                for entry in item:
                    if not isinstance(entry, Mapping):
                        continue
                    entry_value = entry.get("value")
                    if entry_value is not None and entry_value != _REDACTED_SENTINEL:
                        field_name = entry.get("field")
                        if isinstance(field_name, str):
                            key_name = field_name.rsplit(".", 1)[-1]
                            if key_name in _REDACTED_FIELD_VOCABULARY:
                                fields.add(key_name)
                    if isinstance(entry_value, (Mapping, list)):
                        _collect_unredacted_fields(entry_value, fields, provenance=provenance)
                continue
            if key in _REDACTED_FIELD_VOCABULARY:
                if item != _REDACTED_SENTINEL:
                    fields.add(key)
                continue
            _collect_unredacted_fields(item, fields, provenance=provenance)
    elif isinstance(node, list):
        for item in node:
            _collect_unredacted_fields(item, fields, provenance=provenance)


def _collect_keys(node: Any, keys: set[Any], *, skip_top: frozenset[str] = frozenset()) -> None:
    """Collect every mapping key present anywhere in *node*.

    Keys in *skip_top* are skipped together with their subtree when they appear
    as top-level keys of *node*. This is used for the run record's
    ``binding_snapshot``: its ``binding_config`` carries model-backend
    ``default_params`` verbatim (a documented stub-backend parameter is
    ``fixture_map``), so a never-exported field name there is user config, not a
    leaked run column.
    """
    if isinstance(node, Mapping):
        for key, item in node.items():
            if skip_top and key in skip_top:
                continue
            keys.add(key)
            _collect_keys(item, keys)
    elif isinstance(node, list):
        for item in node:
            _collect_keys(item, keys)


def _exclusion_manifest_consistency_errors(manifest: Mapping[str, Any], exclusion: Mapping[str, Any]) -> list[str]:
    """Cross-check the exclusion manifest against its sibling redaction descriptor."""
    redaction = manifest.get("redaction")
    if not isinstance(redaction, Mapping):
        return []
    errors: list[str] = []
    if redaction.get("redacted_fields") != exclusion.get("redacted_fields"):
        errors.append("manifest 'exclusion_manifest.redacted_fields' disagrees with the signed redaction descriptor")
    if redaction.get("redacted_event_count") != exclusion.get("redacted_event_count"):
        errors.append("manifest 'exclusion_manifest.redacted_event_count' disagrees with the signed redaction descriptor")
    return errors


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
    not a run-record field. This is a check of the manifest against the bytes
    the pack carries, not a claim about fields the source may have had outside
    the manifest.
    """
    exclusion = manifest.get("exclusion_manifest")
    if not isinstance(exclusion, Mapping):
        return _CheckOutcome(ok=True, tampered=False, unavailable=False)
    redacted_declared = exclusion.get("redacted_fields")
    excluded_declared = exclusion.get("excluded_fields")
    if not isinstance(redacted_declared, list) or not isinstance(excluded_declared, list):
        return _CheckOutcome(ok=True, tampered=False, unavailable=False)
    events_path = manifest.get("audit_events_file")
    if not isinstance(events_path, str):
        return _CheckOutcome(ok=False, tampered=False, unavailable=True)
    events_content = _file_bytes(files, events_path)
    if events_content is None:
        errors.append("cannot check exclusion manifest completeness: the audit-events file is unavailable")
        return _CheckOutcome(ok=False, tampered=False, unavailable=True)
    try:
        events = decode_ndjson(events_content)
    except ValueError as exc:
        errors.append(f"cannot check exclusion manifest completeness: audit-events file could not be decoded: {exc}")
        return _CheckOutcome(ok=False, tampered=False, unavailable=True)

    observed: set[str] = set()
    unredacted: set[str] = set()
    record_keys: set[Any] = set()
    record_top_keys: set[Any] = set()
    artefact_keys: set[Any] = set()
    event_sentinel_count = 0
    for event in events:
        payload = event.get("payload_json")
        _collect_keys(payload, artefact_keys)
        event_fields: set[str] = set()
        _collect_sentinel_fields(payload, event_fields, provenance=True)
        _collect_unredacted_fields(payload, unredacted, provenance=True)
        if event_fields:
            event_sentinel_count += 1
        observed |= event_fields

    run_record_file = manifest.get("run_record_file")
    if isinstance(run_record_file, str):
        record_content = _file_bytes(files, run_record_file)
        if record_content is None:
            errors.append("cannot check exclusion manifest completeness: the run record file is unavailable")
            return _CheckOutcome(ok=False, tampered=False, unavailable=True)
        try:
            record = json.loads(record_content)
        except (ValueError, RecursionError) as exc:
            errors.append(f"cannot check exclusion manifest completeness: run record could not be decoded: {exc}")
            return _CheckOutcome(ok=False, tampered=False, unavailable=True)
        if isinstance(record, Mapping):
            record_top_keys = set(record)
        _collect_keys(record, record_keys, skip_top=frozenset({"binding_snapshot"}))
        artefact_keys |= record_keys
        _collect_sentinel_fields(record, observed, provenance=True)
        _collect_unredacted_fields(record, unredacted, provenance=True)

    if manifest.get("exporter_identity") == _REDACTED_SENTINEL:
        observed.add("exporter_identity")

    declared_redacted = {item for item in redacted_declared if isinstance(item, str)}
    declared_excluded = {item for item in excluded_declared if isinstance(item, str)}
    return _exclusion_comparison_outcome(
        manifest,
        exclusion,
        declared_redacted,
        declared_excluded,
        observed,
        unredacted,
        record_top_keys,
        artefact_keys,
        event_sentinel_count,
        errors,
    )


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
    """Compare the declared exclusion manifest with the scanned artefacts."""
    tampered = False
    if unredacted:
        errors.append("sensitive field(s) present unredacted in the artefacts: " + ", ".join(sorted(unredacted)))
        tampered = True
    unenumerated = sorted(observed - declared_redacted)
    if unenumerated:
        errors.append("exclusion manifest does not enumerate redacted field(s) present in the artefacts: " + ", ".join(unenumerated))
        tampered = True
    not_observed = sorted(declared_redacted - observed)
    if not_observed:
        errors.append("exclusion manifest enumerates redacted field(s) not found redacted in the artefacts: " + ", ".join(not_observed))
        tampered = True
    unenumerated_excluded = sorted(set(PACK_EXCLUDED_FIELDS) - declared_excluded)
    if unenumerated_excluded:
        errors.append("exclusion manifest does not enumerate excluded field(s) the exporter omits: " + ", ".join(unenumerated_excluded))
        tampered = True
    leaked = sorted((declared_excluded & record_top_keys) | (PACK_NEVER_EXPORTED_FIELDS & artefact_keys))
    if leaked:
        errors.append("exclusion manifest declares excluded field(s) present in the artefacts: " + ", ".join(leaked))
        tampered = True
    declared_count = exclusion.get("redacted_event_count")
    if isinstance(declared_count, int) and not isinstance(declared_count, bool) and declared_count != event_sentinel_count:
        errors.append(f"exclusion manifest 'redacted_event_count' ({declared_count}) does not match the {event_sentinel_count} event(s) containing redacted fields")
        tampered = True
    consistency = _exclusion_manifest_consistency_errors(manifest, exclusion)
    if consistency:
        errors.extend(consistency)
        tampered = True
    return _CheckOutcome(ok=not tampered, tampered=tampered, unavailable=False)


def _truncation_anchor_errors(manifest: Mapping[str, Any], events: list[dict[str, Any]]) -> list[str]:
    """Cross-check the signed truncation descriptor for CONSISTENCY with the events.

    The descriptor is signed, so it cannot be altered without breaking the
    signature; this check proves it AGREES with the events file the pack actually
    carries — the retained count, the first event's id and the predecessor hash
    the run-scoped walk re-anchors on. It is a consistency check, not a proof
    that the stated loss is correct: ``dropped_event_count``,
    ``total_event_count`` and the ``pinned_*`` fields are the exporter's signed
    assertion and are not verified against any external truth. A descriptor that
    contradicts the bytes it travels with fails, rather than passing because
    verification was weakened.
    """
    truncation = manifest.get("truncation")
    if not isinstance(truncation, Mapping):
        return []
    errors: list[str] = []
    if truncation.get("retained_event_count") != len(events):
        errors.append("manifest 'truncation.retained_event_count' does not match the events file")
    # An empty retained set cannot carry a valid descriptor (retained_event_count
    # is at least 1), so the sentinel only keeps this check total for a hostile
    # artefact while the shape check above already reports the empty count.
    first: Mapping[str, Any] = events[0] if events else {}
    if first.get("id") != truncation.get("first_retained_id"):
        errors.append("manifest 'truncation.first_retained_id' does not name the first exported event")
    if first.get("previous_hash") != truncation.get("first_retained_previous_hash"):
        errors.append("manifest 'truncation.first_retained_previous_hash' does not match the first exported event's predecessor")
    return errors


def check_embedded_key(pack: Mapping[str, Any], public_key_pem: str, errors: list[str]) -> None:
    """Cross-check the artefact's embedded key against the supplied key (shared helper).

    Public for the same reason as :func:`check_authorship`: the release-evidence
    verifier reuses this exact rule.
    """
    """Cross-check the artefact's embedded key against the supplied key.

    Records an error when they differ, so a pack cannot be silently re-keyed.
    The embedded key is informational; verification always uses the
    caller-supplied, pre-published key.
    """
    embedded = pack.get("verification_key")
    if not isinstance(embedded, Mapping):
        return
    embedded_pem = embedded.get("public_key_pem")
    if not isinstance(embedded_pem, str) or not embedded_pem:
        return
    supplied_fingerprint = _usable_key_fingerprint(public_key_pem)
    if supplied_fingerprint is None:
        # The supplied key is unusable; check_authorship already refuses. Do not
        # mislabel the (possibly valid) embedded key as the broken one.
        return
    embedded_fingerprint = _usable_key_fingerprint(embedded_pem)
    if embedded_fingerprint is None:
        errors.append("embedded verification key is not a usable PEM public key")
        return
    if embedded_fingerprint != supplied_fingerprint:
        errors.append("the artefact's embedded verification key is not the key supplied for verification")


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


def _usable_key_fingerprint(public_key_pem: str) -> str | None:
    """The fingerprint of a usable PEM public key, or ``None`` if it is unusable."""
    try:
        return key_fingerprint(public_key_pem)
    except (TypeError, ValueError):
        return None


def _key_identity_error(signature: Mapping[str, Any], public_key_pem: str) -> str | None:
    """The reason the signature's declared key id cannot be tied to *public_key_pem*.

    ``None`` means the declared key id matches the supplied key. An unknown,
    missing or unreadable key id is a fail-closed refusal: the signature may
    verify under the supplied key, but the artefact does not name the key the
    verifier was given, so authorship is not confirmed.
    """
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
    """Whether a manifest-LISTED bundle file exceeds the decode ceiling.

    Only listed files are ever decoded, so only they can force a large
    allocation. Checked before decoding; an oversize input reads ``unchecked``
    rather than ``verified``. An unlisted oversize blob is never read and stays
    a plain unlisted-file contradiction.
    """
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
