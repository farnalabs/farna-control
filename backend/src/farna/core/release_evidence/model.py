"""The release-evidence manifest — the canonical payload that gets signed (FAR-2936).

The manifest is a signed statement about one release range: which commits and
tickets it covers, which of the product's already-signed run packs it aggregates
(each referenced by the SHA-256 of the run/delivery record that travels inside
that run's signed pack), the negative evidence (evaluations run, checks that did
not run, and every licence-gate waiver with its owner and expiry), and the
release sign-off (who signed and whether they authored a change in the window).

It records facts the product holds. It does not infer quality or intent: a
skipped check is named as skipped with its recorded reason, a waiver is named
with its owner and expiry, and a signal the product does not record is listed in
``gaps`` rather than fabricated.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from farna.core.release_evidence.range import ReleaseRange

__all__ = [
    "RELEASE_MANIFEST_KIND",
    "RELEASE_MANIFEST_VERSION",
    "CheckOutcome",
    "EvidenceGap",
    "RunReference",
    "SignOff",
    "SkippedCheck",
    "WaiverRecord",
    "build_release_manifest",
    "build_signoff",
]

#: Schema version of the release-evidence manifest.
RELEASE_MANIFEST_VERSION = "1"

#: Stable discriminator so a verifier can tell a release manifest from a run pack.
RELEASE_MANIFEST_KIND = "release-evidence"


@dataclass(frozen=True)
class RunReference:
    """One run whose signed pack the release manifest aggregates."""

    run_id: str
    run_number: int | None
    status: str | None
    record_sha256: str
    matched_refs: tuple[str, ...]
    capture_degraded: bool = False
    degraded_capture_count: int = 0
    degraded_capture_classes: tuple[str, ...] = ()

    def to_json(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,  # nosemgrep: python-duplicate-string-literal - existing release manifest keys; capture fields sit inside this dict
            "run_number": self.run_number,
            "status": self.status,
            "capture_degraded": self.capture_degraded,
            "degraded_capture_count": self.degraded_capture_count,
            "degraded_capture_classes": list(self.degraded_capture_classes),
            "record_sha256": self.record_sha256,
            "matched_refs": list(self.matched_refs),
        }


@dataclass(frozen=True)
class CheckOutcome:
    """One recorded check result, as the product persisted it."""

    run_id: str | None
    check_id: str
    check_type: str | None
    outcome: str
    passed: bool
    score: float | None
    error_code: str | None

    def to_json(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "check_id": self.check_id,
            "check_type": self.check_type,
            "outcome": self.outcome,
            "passed": self.passed,
            "score": self.score,
            "error_code": self.error_code,
        }


@dataclass(frozen=True)
class SkippedCheck:
    """A check that did not run, with the product's recorded reason."""

    scope: str
    name: str
    state: str
    reason: str
    run_id: str | None = None

    def to_json(self) -> dict[str, Any]:
        return {
            "scope": self.scope,
            "run_id": self.run_id,
            "name": self.name,
            "state": self.state,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class WaiverRecord:
    """A licence-gate waiver or baseline with its owner and expiry."""

    finding_key: str
    package_name: str
    licence: str
    severity: str
    kind: str
    owner_identity: str
    reason: str
    expires_at: str
    expired: bool

    def to_json(self) -> dict[str, Any]:
        return {
            "finding_key": self.finding_key,
            "package_name": self.package_name,
            "licence": self.licence,
            "severity": self.severity,
            "kind": self.kind,
            "owner_identity": self.owner_identity,
            "reason": self.reason,
            "expires_at": self.expires_at,
            "expired": self.expired,
        }


@dataclass(frozen=True)
class EvidenceGap:
    """A signal the product genuinely does not record, named honestly."""

    signal: str
    detail: str

    def to_json(self) -> dict[str, Any]:
        return {"signal": self.signal, "detail": self.detail}


@dataclass(frozen=True)
class SignOff:
    """Who signed the release evidence and whether they authored a change in it."""

    signer_identity: str
    signer_emails: tuple[str, ...]
    signed_at: str
    authored_in_window: bool
    authored_refs: tuple[str, ...]

    def to_json(self) -> dict[str, Any]:
        return {
            "signer_identity": self.signer_identity,
            "signer_emails": list(self.signer_emails),
            "signed_at": self.signed_at,
            "authored_in_window": self.authored_in_window,
            "authored_refs": list(self.authored_refs),
        }


def _normalise_emails(emails: Sequence[str]) -> tuple[str, ...]:
    return tuple(sorted({email.strip().lower() for email in emails if email and email.strip()}))


def build_signoff(*, signer_identity: str, signer_emails: Sequence[str], range_: ReleaseRange, signed_at: str) -> SignOff:
    """Record who signed and whether any commit in the window carries their email.

    This is recording, not enrichment: authorship is a plain email comparison
    against the commits in the range. A signer with no supplied email cannot be
    evaluated and is recorded as not authored (with a gap added by the caller).
    """
    if not signer_identity.strip():
        raise ValueError("a release sign-off requires a signer identity")
    normalised = _normalise_emails(signer_emails)
    emails = set(normalised)
    authored = tuple(commit.sha for commit in range_.commits if commit.author_email.strip().lower() in emails)
    return SignOff(
        signer_identity=signer_identity.strip(),
        signer_emails=normalised,
        signed_at=signed_at,
        authored_in_window=bool(authored),
        authored_refs=authored,
    )


def _evaluation_summary(outcomes: Sequence[CheckOutcome]) -> dict[str, Any]:
    return {
        "ran": len(outcomes),  # nosemgrep: python-duplicate-string-literal - existing evaluation summary keys; rule span crossed changed file
        "passed": sum(1 for outcome in outcomes if outcome.outcome == "pass"),  # nosemgrep: python-duplicate-string-literal - existing evaluation vocabulary; rule span crossed changed file
        "failed": sum(1 for outcome in outcomes if outcome.outcome == "fail"),
        "errored": sum(1 for outcome in outcomes if outcome.outcome == "error"),
        "results": [outcome.to_json() for outcome in sorted(outcomes, key=lambda item: (item.run_id or "", item.check_id, item.outcome))],
    }


def build_release_manifest(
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
) -> dict[str, Any]:
    """Assemble the canonical release-evidence manifest payload.

    Every list is sorted by a stable key so the same inputs always canonicalise
    to the same bytes (the verifier re-serialises the manifest to check the
    signature, so ordering must be deterministic).
    """
    return {
        "manifest_version": RELEASE_MANIFEST_VERSION,
        "kind": RELEASE_MANIFEST_KIND,
        "organisation_id": organisation_id,
        "exporter_identity": exporter_identity,
        "created_at": created_at,
        "release": range_.to_json(),
        "runs": [run.to_json() for run in sorted(runs, key=lambda item: item.run_id)],
        "negative_evidence": {
            "evaluations": _evaluation_summary(check_outcomes),
            "skipped_checks": [check.to_json() for check in sorted(skipped_checks, key=lambda item: (item.run_id or "", item.name, item.state))],
            "waivers": [waiver.to_json() for waiver in sorted(waivers, key=lambda item: (item.finding_key, item.kind))],
            "gaps": [gap.to_json() for gap in sorted(gaps, key=lambda item: (item.signal, item.detail))],
        },
        "signoff": signoff.to_json(),
    }
