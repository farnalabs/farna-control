"""Deterministic verdict for the licence and dependency gate (FAR-2935).

The verdict is a pure function of three inputs: the scanned dependency
inventory, the licence policy, and the waivers in force. Nothing here reads the
clock implicitly, calls a model, or touches the network — ``now`` is passed in —
so the same inputs always produce the same verdict and the same
``verdict_hash``.

A finding blocks when its licence is forbidden by the policy or its severity is
one of the policy's blocking severities. A blocking finding is suppressed only
by an ACTIVE waiver: an expired waiver no longer suppresses, which is the whole
point of carrying an expiry. Baseline waivers are evaluated exactly like any
other waiver, and the suppressed findings are listed at the top level of the
verdict so they appear in the first run's output rather than being buried.

This module also defines :class:`WaiverView`, the pure in-memory shape the
persistence layer maps rows onto. Keeping the decision independent of SQLAlchemy
lets the acceptance criteria (introduced violation fails; baseline does not;
expired waiver stops suppressing; two runs agree) be proved without a database.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

from farna.core.licence_gate.policy import (
    SEVERITY_LOW,
    LicencePolicy,
    normalise_licence,
)
from farna.core.licence_gate.scanner import Dependency, manifest_fingerprint

KIND_BASELINE = "baseline"
KIND_WAIVER = "waiver"
KINDS: tuple[str, ...] = (KIND_BASELINE, KIND_WAIVER)

RULE_FORBIDDEN = "forbidden_licence"
RULE_SEVERITY = "blocking_severity"
RULE_ADVISORY = "advisory"


def _as_utc(value: datetime) -> datetime:
    """Treat a naive datetime as UTC; the DB stores timezone-aware values."""
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def finding_key(package_name: str, licence: str) -> str:
    """Stable identity of a finding: a package under a licence obligation.

    The version is deliberately excluded. A version bump of the same package
    under the same licence does not create a new obligation, while a licence
    change does (and therefore produces a different key that an old waiver
    cannot suppress).
    """
    payload = f"{package_name.strip().lower()}\x00{normalise_licence(licence)}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class WaiverView:
    """A waiver as the decision function sees it (pure, no ORM import)."""

    finding_key: str
    kind: str
    owner_account_id: str
    owner_identity: str
    created_at: datetime
    reason: str
    expires_at: datetime

    def __post_init__(self) -> None:
        if self.kind not in KINDS:
            raise ValueError(f"unknown waiver kind {self.kind!r}")
        if not self.finding_key:
            raise ValueError("waiver finding_key must not be empty")
        if not self.owner_identity.strip():
            raise ValueError("waiver owner_identity must not be empty")
        if not self.reason.strip():
            raise ValueError("waiver reason must not be empty")

    def is_active(self, now: datetime) -> bool:
        return _as_utc(self.expires_at) > _as_utc(now)


@dataclass(frozen=True)
class Finding:
    """One dependency's determined licence status."""

    package_name: str
    version: str
    licence: str
    severity: str
    rule: str
    key: str
    blocking: bool
    suppressed_by: str | None = None
    suppressed_by_owner: str | None = None
    suppressed_by_expiry: datetime | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "package": self.package_name,
            "version": self.version,
            "licence": self.licence,
            "severity": self.severity,
            "rule": self.rule,
            "finding_key": self.key,
            "blocking": self.blocking,
            "suppressed_by": self.suppressed_by,
            "suppressed_by_owner": self.suppressed_by_owner,
            "suppressed_by_expiry": _iso(self.suppressed_by_expiry),
        }


def _iso(value: datetime | None) -> str | None:
    return None if value is None else _as_utc(value).isoformat()


@dataclass(frozen=True)
class GateVerdict:
    """The complete, reproducible outcome of one gate run."""

    verdict: str
    policy_version: str
    verdict_hash: str
    dependencies: tuple[dict[str, Any], ...]
    findings: tuple[Finding, ...]
    blocking: tuple[Finding, ...]
    baseline: tuple[Finding, ...]
    waived: tuple[Finding, ...]
    expired: tuple[Finding, ...]
    counts: dict[str, int]

    @property
    def passed(self) -> bool:
        return self.verdict == "pass"

    def to_dict(self) -> dict[str, Any]:
        """The run/report output.

        ``baseline`` is a TOP-LEVEL key, not nested under counts, so a first
        run's report shows accepted pre-existing violations immediately.
        """
        return {
            "verdict": self.verdict,
            "passed": self.passed,
            "policy_version": self.policy_version,
            "verdict_hash": self.verdict_hash,
            "counts": dict(self.counts),
            "baseline": [finding.to_dict() for finding in self.baseline],
            "waived": [finding.to_dict() for finding in self.waived],
            "expired_waivers": [finding.to_dict() for finding in self.expired],
            "blocking": [finding.to_dict() for finding in self.blocking],
            "findings": [finding.to_dict() for finding in self.findings],
            "dependencies": list(self.dependencies),
        }


def _classify(dependency: Dependency, policy: LicencePolicy) -> Finding:
    licence = dependency.licence.strip()
    forbidden = bool(licence) and policy.is_forbidden(licence)
    if forbidden:
        severity = "critical"
    elif licence:
        severity = policy.severity_for(licence)
    else:
        severity = policy.unknown_licence_severity
    if forbidden:
        rule = RULE_FORBIDDEN
    elif severity in policy.blocking_severities:
        rule = RULE_SEVERITY
    else:
        rule = RULE_ADVISORY
    return Finding(
        package_name=dependency.name,
        version=dependency.version,
        licence=licence,
        severity=severity,
        rule=rule,
        key=finding_key(dependency.name, licence),
        blocking=policy.blocks(licence, severity),
    )


def evaluate(
    dependencies: tuple[Dependency, ...] | list[Dependency],
    policy: LicencePolicy,
    waivers: tuple[WaiverView, ...] | list[WaiverView] = (),
    *,
    now: datetime,
) -> GateVerdict:
    """Decide the gate from a dependency inventory, policy and waivers."""
    ordered = tuple(sorted(dependencies, key=lambda dep: (dep.name, dep.version, dep.licence, dep.manifest)))
    classified = [_classify(dependency, policy) for dependency in ordered]
    findings = tuple(finding for finding in classified if finding.severity != SEVERITY_LOW)

    by_key: dict[str, list[WaiverView]] = {}
    for waiver in waivers:
        by_key.setdefault(waiver.finding_key, []).append(waiver)

    resolved: list[Finding] = []
    blocking: list[Finding] = []
    baseline: list[Finding] = []
    waived: list[Finding] = []
    expired: list[Finding] = []

    for finding in findings:
        matching = sorted(
            by_key.get(finding.key, []),
            key=lambda waiver: (waiver.kind != KIND_BASELINE, _as_utc(waiver.created_at), waiver.owner_account_id),
        )
        active = [waiver for waiver in matching if waiver.is_active(now)]
        # A waiver is the sanctioned way to accept a finding the policy says
        # requires one. A policy may block a severity it does not allow to be
        # waived; such a finding stays blocking even with a waiver present.
        waivable = policy.requires_waiver(finding.licence, finding.severity)
        if active and waivable:
            winner = active[0]
            suppressed = replace(
                finding,
                suppressed_by=winner.kind,
                suppressed_by_owner=winner.owner_identity,
                suppressed_by_expiry=winner.expires_at,
            )
            resolved.append(suppressed)
            (baseline if winner.kind == KIND_BASELINE else waived).append(suppressed)
            continue
        resolved.append(finding)
        if matching and not active:
            expired.append(finding)
        if finding.blocking:
            blocking.append(finding)

    ordered_findings = tuple(resolved)
    dependencies_out = tuple(
        {
            "package": dependency.name,
            "version": dependency.version,
            "licence": dependency.licence,
            "manifest": dependency.manifest,
        }
        for dependency in ordered
    )
    counts = {
        "dependencies": len(ordered),
        "findings": len(ordered_findings),
        "blocking": len(blocking),
        "baseline": len(baseline),
        "waived": len(waived),
        "expired_waivers": len(expired),
    }
    verdict = "fail" if blocking else "pass"
    verdict_hash = _verdict_hash(ordered, policy, waivers)
    return GateVerdict(
        verdict=verdict,
        policy_version=policy.version,
        verdict_hash=verdict_hash,
        dependencies=dependencies_out,
        findings=ordered_findings,
        blocking=tuple(blocking),
        baseline=tuple(baseline),
        waived=tuple(waived),
        expired=tuple(expired),
        counts=counts,
    )


def _verdict_hash(dependencies: tuple[Dependency, ...], policy: LicencePolicy, waivers: tuple[WaiverView, ...] | list[WaiverView]) -> str:
    """Canonical hash over the inventory, policy version and waiver state."""
    payload = {
        "manifest": manifest_fingerprint(dependencies),
        "policy_version": policy.version,
        "waivers": sorted(
            (
                {
                    "finding_key": waiver.finding_key,
                    "kind": waiver.kind,
                    "owner": waiver.owner_account_id,
                    "expires_at": _iso(waiver.expires_at),
                }
                for waiver in waivers
            ),
            key=lambda entry: (entry["finding_key"], entry["kind"], entry["owner"], entry["expires_at"] or ""),
        ),
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def baseline_findings_hash(findings: tuple[Finding, ...] | list[Finding]) -> str:
    """Stable hash of the finding set a baseline accepted."""
    keys = sorted({finding.key for finding in findings})
    return hashlib.sha256(json.dumps(keys, separators=(",", ":")).encode("utf-8")).hexdigest()
