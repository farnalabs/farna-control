"""Release evidence over the run packs the product already signs (FAR-2936).

Entry 7 of the evidence catalogue MVP: a signed manifest scoped to an explicit
release range, aggregating the product's already-signed per-run packs, recording
negative evidence (evaluations, skipped checks, waivers) and a release sign-off,
and exportable/verifiable offline with only the manifest and the published key.

Build side: :func:`farna.core.release_evidence.build.build_release_evidence`.
Verify side: :func:`farna.core.release_evidence.verify.verify_release_manifest`.

This package ``__init__`` deliberately imports only the pure, DB-free modules so
``release-evidence verify`` stays genuinely offline; the database collectors live
in :mod:`farna.core.release_evidence.collect` and are imported by the build path
alone.
"""

from __future__ import annotations

from farna.core.release_evidence.build import build_release_evidence
from farna.core.release_evidence.export import encode_release_evidence
from farna.core.release_evidence.model import (
    RELEASE_MANIFEST_KIND,
    RELEASE_MANIFEST_VERSION,
    CheckOutcome,
    EvidenceGap,
    RunReference,
    SignOff,
    SkippedCheck,
    WaiverRecord,
    build_release_manifest,
    build_signoff,
)
from farna.core.release_evidence.range import (
    ReleaseCommit,
    ReleaseRange,
    ReleaseRangeError,
    build_release_range,
    collect_git_range,
    parse_far_ids,
)
from farna.core.release_evidence.sign import sign_release_manifest
from farna.core.release_evidence.verify import ReleaseManifestVerification, verify_release_manifest

__all__ = [
    "RELEASE_MANIFEST_KIND",
    "RELEASE_MANIFEST_VERSION",
    "CheckOutcome",
    "EvidenceGap",
    "ReleaseCommit",
    "ReleaseManifestVerification",
    "ReleaseRange",
    "ReleaseRangeError",
    "RunReference",
    "SignOff",
    "SkippedCheck",
    "WaiverRecord",
    "build_release_evidence",
    "build_release_manifest",
    "build_release_range",
    "build_signoff",
    "collect_git_range",
    "encode_release_evidence",
    "parse_far_ids",
    "sign_release_manifest",
    "verify_release_manifest",
]
