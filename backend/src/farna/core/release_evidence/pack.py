"""The release evidence pack: one zip holding a release and its run records.

No new format or crypto. The pack is an ordinary evidence pack
(:func:`farna.core.evidence_pack.build.build_evidence_pack`) whose bundle files
are stored as zip members instead of base64 strings:

* ``pack.json`` - pack version, signed manifest, signature, published key;
* ``release-evidence.json`` - the signed release manifest (verifiable on its own
  with ``release-evidence verify``);
* ``runs/<run_id>/run-record.json`` - the exact bytes each run pack signs;
* ``audit-events.ndjson`` - empty (the release pack carries no audit chain).

:func:`verify_release_pack` needs only the zip and the published public key.
The input is untrusted: member count and sizes are bounded, duplicate and
traversal names are rejected, and every failure is an invalid result.
"""

from __future__ import annotations

import base64
import io
import json
import zipfile
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from farna.core.evidence_pack.build import build_evidence_pack
from farna.core.evidence_pack.canonical import canonical_json_bytes
from farna.core.evidence_pack.manifest import RUN_RECORD_FILE, sha256_hex
from farna.core.evidence_pack.signing import key_fingerprint
from farna.core.evidence_pack.verify import verify_evidence_pack
from farna.core.release_evidence.export import encode_release_evidence
from farna.core.release_evidence.verify import verify_release_manifest

__all__ = [
    "MAX_PACK_BYTES",
    "PACK_ENVELOPE_FILE",
    "RELEASE_EVIDENCE_FILE",
    "ReleasePackError",
    "ReleasePackVerification",
    "build_release_pack",
    "run_record_path",
    "verify_release_pack",
]

PACK_ENVELOPE_FILE = "pack.json"
RELEASE_EVIDENCE_FILE = "release-evidence.json"

#: Ceilings applied when building AND verifying, so a pack that can be built can
#: always be verified and a hostile one cannot exhaust memory.
MAX_PACK_BYTES = 64 * 1024 * 1024
_MAX_MEMBERS = 5_000
_MAX_MEMBER_BYTES = 32 * 1024 * 1024
_MAX_TOTAL_BYTES = 256 * 1024 * 1024

_ZIP_DATE = (1980, 1, 1, 0, 0, 0)


class ReleasePackError(ValueError):
    """The pack cannot be built within its limits."""


@dataclass(frozen=True)
class ReleasePackVerification:
    """The outcome of verifying a release pack."""

    valid: bool
    errors: tuple[str, ...]
    #: True when the pack names a different signing key than the one supplied:
    #: it could not be checked, which is not the same as having been tampered with.
    key_mismatch: bool = False
    manifest: Mapping[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"valid": self.valid, "key_mismatch": self.key_mismatch, "errors": list(self.errors)}


def run_record_path(run_id: str) -> str:
    """The bundle path of one run's record."""
    return f"runs/{run_id}/{RUN_RECORD_FILE}"


def build_release_pack(envelope: Mapping[str, Any], run_records: Mapping[str, bytes], *, private_key_pem: str) -> bytes:
    """Zip the signed release *envelope* and its run records, signing the whole.

    *run_records* must hold exactly the runs the release manifest names.
    """
    manifest = envelope["manifest"]
    run_ids = [run["run_id"] for run in manifest["runs"]]
    if sorted(run_ids) != sorted(run_records):
        raise ReleasePackError("the run records do not match the runs the release manifest names")
    bundle = {RELEASE_EVIDENCE_FILE: encode_release_evidence(envelope)}
    bundle.update({run_record_path(run_id): run_records[run_id] for run_id in run_ids})
    pack = build_evidence_pack(
        organisation_id=manifest["organisation_id"],
        events=[],
        extra_files=bundle,
        run_ids=run_ids,
        exporter_identity=manifest["exporter_identity"],
        created_at=manifest["created_at"],
        private_key_pem=private_key_pem,
    )
    files = {path: base64.b64decode(blob["content_b64"]) for path, blob in pack.pop("files").items()}
    members = {PACK_ENVELOPE_FILE: canonical_json_bytes(pack), **files}
    if len(members) > _MAX_MEMBERS or any(len(content) > _MAX_MEMBER_BYTES for content in members.values()):
        raise ReleasePackError("the release pack exceeds its member limits; narrow the release range")
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name in sorted(members):
            info = zipfile.ZipInfo(name, date_time=_ZIP_DATE)
            archive.writestr(info, members[name], compress_type=zipfile.ZIP_DEFLATED)
    data = buffer.getvalue()
    if len(data) > MAX_PACK_BYTES or sum(map(len, members.values())) > _MAX_TOTAL_BYTES:
        raise ReleasePackError("the release pack exceeds its size limit; narrow the release range")
    return data


def _unsafe_name(name: str) -> bool:
    if not name or name.startswith("/") or "\\" in name or ":" in name or "\x00" in name:
        return True
    return any(part in {"", ".", ".."} for part in name.split("/"))


def _read_members(data: bytes) -> dict[str, bytes]:
    """Read every zip member under the limits, raising ``ValueError`` otherwise."""
    if len(data) > MAX_PACK_BYTES:
        raise ValueError("the pack is larger than the size limit")
    members: dict[str, bytes] = {}
    total = 0
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        infos = archive.infolist()
        if len(infos) > _MAX_MEMBERS:
            raise ValueError("the pack has too many members")
        for info in infos:
            # ``orig_filename`` is the name as stored: ``filename`` is already
            # normalised by zipfile (NUL truncation, separator rewriting).
            name = info.orig_filename
            if _unsafe_name(name) or name != info.filename:
                raise ValueError(f"the pack holds an unsafe member name {name[:80]!r}")
            if name in members:
                raise ValueError(f"the pack holds a duplicate member {name[:80]!r}")
            with archive.open(info) as handle:
                content = handle.read(_MAX_MEMBER_BYTES + 1)
            total += len(content)
            if len(content) > _MAX_MEMBER_BYTES or total > _MAX_TOTAL_BYTES:
                raise ValueError("the pack's uncompressed content exceeds the size limit")
            members[name] = content
    return members


def _json_object(content: bytes, label: str) -> dict[str, Any]:
    document = json.loads(content.decode("utf-8"))
    if not isinstance(document, dict):
        raise ValueError(f"{label} must be a JSON object")
    return document


def _run_errors(release: Mapping[str, Any], members: Mapping[str, bytes], signed_run_ids: object) -> list[str]:
    """Cross-check the release manifest's runs against the bundled run records."""
    runs = release.get("runs")
    if not isinstance(runs, list):
        return ["the release manifest's runs are malformed"]
    for run in runs:
        if not isinstance(run, Mapping) or not isinstance(run.get("run_id"), str):
            return ["the release manifest's runs are malformed"]
    errors: list[str] = []
    run_ids = [run["run_id"] for run in runs]
    if len(set(run_ids)) != len(run_ids):
        errors.append("the release manifest names a run more than once")
    if signed_run_ids != sorted(set(run_ids)):
        errors.append("the pack's run ids do not match the release manifest's runs")
    for run in runs:
        content = members.get(run_record_path(run["run_id"]))
        if content is None:
            errors.append(f"the run record for run {run['run_id']!r} is missing")
        elif sha256_hex(content) != run.get("record_sha256"):
            errors.append(f"the run record for run {run['run_id']!r} does not match the release manifest's digest")
    expected = {run_record_path(run_id) for run_id in run_ids}
    errors.extend(f"the pack holds a run record the release does not name: {name!r}" for name in sorted(members) if name.startswith("runs/") and name not in expected)
    return errors


def _verify(data: bytes, public_key_pem: str) -> ReleasePackVerification:
    members = _read_members(data)
    envelope_bytes = members.pop(PACK_ENVELOPE_FILE, None)
    release_bytes = members.get(RELEASE_EVIDENCE_FILE)
    if envelope_bytes is None or release_bytes is None:
        return ReleasePackVerification(valid=False, errors=(f"the pack lacks {PACK_ENVELOPE_FILE} or {RELEASE_EVIDENCE_FILE}",))
    pack = _json_object(envelope_bytes, PACK_ENVELOPE_FILE)
    if "files" in pack:
        return ReleasePackVerification(valid=False, errors=(f"{PACK_ENVELOPE_FILE} must not embed files",))
    pack["files"] = {name: {"content_b64": base64.b64encode(content).decode("ascii")} for name, content in members.items()}

    outer = verify_evidence_pack(pack, public_key_pem=public_key_pem)
    errors = list(outer.errors)
    signature = pack.get("signature")
    key_id = signature.get("key_id") if isinstance(signature, Mapping) else None
    key_mismatch = isinstance(key_id, str) and key_id != key_fingerprint(public_key_pem)

    release_envelope = _json_object(release_bytes, RELEASE_EVIDENCE_FILE)
    inner = verify_release_manifest(release_envelope, public_key_pem=public_key_pem)
    errors.extend(inner.errors)
    release = release_envelope.get("manifest")
    signed = pack.get("manifest")
    if not isinstance(release, Mapping) or not isinstance(signed, Mapping):
        return ReleasePackVerification(valid=False, errors=tuple(errors), key_mismatch=key_mismatch)
    if release.get("organisation_id") != signed.get("organisation_id"):
        errors.append("the release manifest and the pack name different organisations")
    errors.extend(_run_errors(release, members, signed.get("run_ids")))
    valid = outer.valid and inner.valid and not errors
    return ReleasePackVerification(valid=valid, errors=tuple(errors), key_mismatch=key_mismatch, manifest=release)


def verify_release_pack(data: bytes, *, public_key_pem: str) -> ReleasePackVerification:
    """Verify a release pack using only its bytes and the published key.

    Never raises: hostile or corrupt input is ``valid=False`` with the reason.
    """
    try:
        return _verify(data, public_key_pem)
    except Exception as exc:
        return ReleasePackVerification(valid=False, errors=(f"the release pack could not be read: {type(exc).__name__}: {exc}",))
