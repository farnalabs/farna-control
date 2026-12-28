"""Assemble — and sign — a release-evidence manifest (FAR-2936).

The orchestrator: take the release range, the collected run/check/waiver records
and the sign-off, build the canonical manifest, sign it with the instance's
Ed25519 key, and return the self-contained envelope the exporter writes.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, cast

from farna.core.evidence_redaction import REDACTED_SENTINEL
from farna.core.release_evidence.model import (
    CheckOutcome,
    EvidenceGap,
    RunReference,
    SignOff,
    SkippedCheck,
    WaiverRecord,
    build_release_manifest,
)
from farna.core.release_evidence.range import ReleaseRange
from farna.core.release_evidence.sign import sign_release_manifest
from farna.credential_redaction import scrub_credentials

__all__ = ["build_release_evidence"]


def build_release_evidence(
    *,
    organisation_id: str,
    exporter_identity: str,
    created_at: str,
    range_: ReleaseRange,
    runs: Sequence[RunReference],
    check_outcomes: Sequence[CheckOutcome],
    skipped_checks: Sequence[SkippedCheck],
    waivers: Sequence[WaiverRecord],
    gaps: Sequence[EvidenceGap],
    signoff: SignOff,
    private_key_pem: str,
    signoff_history: Sequence[Mapping[str, Any]] = (),
    declared_tickets: Sequence[str] = (),
) -> dict[str, Any]:
    """Build and sign the release-evidence envelope.

    Every string in the manifest (commit subjects, identities, waiver and
    skipped-check reasons, refs, history) is masked for credential-shaped values
    BEFORE signing, so none can enter the signed artefact. Keys are not treated
    as credential names: the manifest's schema keys (``finding_key``) are not
    secrets.
    """
    manifest = build_release_manifest(
        organisation_id=organisation_id,
        exporter_identity=exporter_identity,
        created_at=created_at,
        range_=range_,
        runs=runs,
        check_outcomes=check_outcomes,
        skipped_checks=skipped_checks,
        waivers=waivers,
        gaps=gaps,
        signoff=signoff,
        signoff_history=signoff_history,
        declared_tickets=declared_tickets,
    )
    scrubbed, _changed = scrub_credentials(manifest, sentinel=REDACTED_SENTINEL, scrub_keys=False)
    return sign_release_manifest(cast("dict[str, object]", scrubbed), private_key_pem)
