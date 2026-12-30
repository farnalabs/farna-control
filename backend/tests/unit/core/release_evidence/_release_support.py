"""Shared builders for the release-pack tests."""

from __future__ import annotations

import io
import json
import zipfile
from collections.abc import Callable, Mapping

from farna.core.evidence_pack.manifest import sha256_hex
from farna.core.release_evidence.build import build_release_evidence
from farna.core.release_evidence.model import RunReference, build_signoff
from farna.core.release_evidence.pack import build_release_pack
from farna.core.release_evidence.range import build_release_range

ORG = "00000000-0000-0000-0000-0000000000aa"
RUN_ID = "11111111-1111-1111-1111-111111111111"
RECORD = b'{"run_id":"11111111-1111-1111-1111-111111111111","status":"complete"}'
CREATED_AT = "2026-12-06T10:00:00+00:00"


def release_pack(private_pem: str, *, org: str = ORG, from_ref: str = "v1.0.0", to_ref: str = "v1.1.0") -> bytes:
    range_ = build_release_range(from_ref, to_ref, [{"sha": "a" * 40, "subject": "feat(FAR-101): x", "author_email": "dev@example.com"}])
    envelope = build_release_evidence(
        organisation_id=org,
        exporter_identity="pack-test",
        created_at=CREATED_AT,
        range_=range_,
        runs=(RunReference(run_id=RUN_ID, run_number=1, status="complete", record_sha256=sha256_hex(RECORD), matched_refs=("FAR-101",)),),
        check_outcomes=(),
        skipped_checks=(),
        waivers=(),
        gaps=(),
        signoff=build_signoff(signer_identity="Rae", signer_emails=("rae@example.com",), range_=range_, signed_at=CREATED_AT),
        private_key_pem=private_pem,
    )
    return build_release_pack(envelope, {RUN_ID: RECORD}, private_key_pem=private_pem)


def members_of(data: bytes) -> dict[str, bytes]:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def zipped(members: Mapping[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, content in members.items():
            archive.writestr(name, content)
    return buffer.getvalue()


def edit_json(data: bytes, member: str, edit: Callable[[dict], None]) -> bytes:
    members = members_of(data)
    document = json.loads(members[member])
    edit(document)
    members[member] = json.dumps(document).encode()
    return zipped(members)


def resigned(data: bytes, private_pem: str, edit_release: Callable[[dict], None]) -> bytes:
    """Re-sign BOTH signatures after editing the release manifest.

    Models a key holder producing an internally inconsistent pack, so the
    release-level cross-checks are exercised independently of the signatures.
    """
    from farna.core.evidence_pack.signing import sign_manifest
    from farna.core.release_evidence.export import encode_release_evidence
    from farna.core.release_evidence.sign import sign_release_manifest

    members = members_of(data)
    release = json.loads(members["release-evidence.json"])["manifest"]
    edit_release(release)
    members["release-evidence.json"] = encode_release_evidence(sign_release_manifest(release, private_pem))
    outer = json.loads(members["pack.json"])
    for entry in outer["manifest"]["files"]:
        entry["sha256"] = sha256_hex(members[entry["path"]])
        entry["size"] = len(members[entry["path"]])
    outer["signature"] = sign_manifest(outer["manifest"], private_pem)
    members["pack.json"] = json.dumps(outer).encode()
    return zipped(members)


__all__ = ["CREATED_AT", "ORG", "RECORD", "RUN_ID", "edit_json", "members_of", "release_pack", "resigned", "zipped"]
