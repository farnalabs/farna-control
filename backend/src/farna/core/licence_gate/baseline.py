"""Baseline capture, waiver loading and the gate runner (FAR-2935).

Baseline ownership is the load-bearing rule here. A baseline waiver is a record
of a decision a named person made, so it can only be created from an explicit
operator acceptance AND a real human account. There is no placeholder owner and
no implicit acceptance: when the operator does not accept, nothing is written,
and :func:`farna.core.licence_gate.verdict.evaluate` fails closed on the
pre-existing violations because it has no waiver to suppress them with.

The async helpers resolve the install under the caller's organisation first.
The three gate tables carry no ``organisation_id`` of their own (they are
children of ``collection_install``), so resolving the parent is what applies the
tenant boundary.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from farna.core.licence_gate.policy import LicencePolicy, default_policy
from farna.core.licence_gate.scanner import Dependency, collect_dependencies
from farna.core.licence_gate.verdict import (
    KIND_BASELINE,
    Finding,
    GateVerdict,
    WaiverView,
    baseline_findings_hash,
    evaluate,
)
from farna.db.models.account import KIND_HUMAN, Account
from farna.db.models.collection_install import CollectionInstall
from farna.db.models.licence_gate import (
    LicenceGateBaseline,
    LicenceGateVerdict,
    LicenceGateWaiver,
)

#: Identities that are never a real operator. The account-existence check is the
#: real guard; this list stops an obvious placeholder being snapshotted even when
#: a row happens to exist.
_PLACEHOLDER_IDENTITIES = frozenset({"", "unknown", "system", "operator", "placeholder", "n/a", "none", "null"})

_IDENTITY_MAX_LENGTH = 320


class BaselineError(ValueError):
    """A baseline could not be captured; the gate fails closed."""


class BaselineNotAcceptedError(BaselineError):
    """The installing operator did not explicitly accept the baseline."""


class BaselineOwnerError(BaselineError):
    """The baseline has no real human owner, so it must not be written."""


@dataclass(frozen=True)
class BaselineSpec:
    """One waiver row a baseline capture will persist."""

    finding_key: str
    package_name: str
    licence: str
    severity: str
    rule: str
    owner_account_id: uuid.UUID
    owner_identity: str
    reason: str
    created_at: datetime
    expires_at: datetime


def _as_utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _validate_owner(owner_account_id: uuid.UUID | None, owner_identity: str | None) -> None:
    if owner_account_id is None:
        raise BaselineOwnerError("a baseline requires the installing operator's account id; there is no placeholder owner")
    if owner_account_id.int == 0:
        raise BaselineOwnerError("a baseline owner may not be the nil UUID")
    identity = (owner_identity or "").strip()
    if not identity:
        raise BaselineOwnerError("a baseline requires the operator's identity; there is no placeholder owner")
    if identity.lower() in _PLACEHOLDER_IDENTITIES:
        raise BaselineOwnerError(f"'{identity}' is a placeholder, not a real operator identity")
    if len(identity) > _IDENTITY_MAX_LENGTH:
        raise BaselineOwnerError("operator identity is too long to snapshot")


def build_baseline_specs(
    findings: tuple[Finding, ...] | list[Finding],
    *,
    policy: LicencePolicy,
    accepted: bool,
    owner_account_id: uuid.UUID | None,
    owner_identity: str | None,
    reason: str,
    now: datetime,
    expires_at: datetime | None = None,
) -> tuple[BaselineSpec, ...]:
    """Build the baseline waiver specs, refusing absent acceptance or owner.

    Only BLOCKING findings are captured: a baseline accepts the violations that
    exist at install time, not advisory notes.
    """
    if not accepted:
        raise BaselineNotAcceptedError("the installing operator did not explicitly accept the baseline; no baseline is written and the gate fails closed")
    if not reason or not reason.strip():
        raise BaselineError("a baseline requires a reason")
    _validate_owner(owner_account_id, owner_identity)
    assert owner_account_id is not None  # narrowed by _validate_owner
    identity = (owner_identity or "").strip()
    captured_at = _as_utc(now)
    expires = _as_utc(expires_at) if expires_at is not None else captured_at + timedelta(days=policy.baseline_expiry_days)
    if expires <= captured_at:
        raise BaselineError("a baseline expiry must be in the future")
    specs: list[BaselineSpec] = []
    for finding in sorted(findings, key=lambda item: (item.package_name, item.key)):
        if not finding.blocking:
            continue
        specs.append(
            BaselineSpec(
                finding_key=finding.key,
                package_name=finding.package_name,
                licence=finding.licence,
                severity=finding.severity,
                rule=finding.rule,
                owner_account_id=owner_account_id,
                owner_identity=identity,
                reason=reason.strip(),
                created_at=captured_at,
                expires_at=expires,
            )
        )
    return tuple(specs)


async def _resolve_install(session: AsyncSession, *, org_id: uuid.UUID, install_id: uuid.UUID) -> CollectionInstall:
    stmt = select(CollectionInstall).where(
        CollectionInstall.install_id == install_id,
        CollectionInstall.organisation_id == org_id,
    )
    install = (await session.execute(stmt)).scalars().first()
    if install is None:
        raise BaselineError(f"collection install {install_id} not found in this organisation")
    return install


async def _resolve_operator(session: AsyncSession, account_id: uuid.UUID) -> tuple[uuid.UUID, str]:
    account = await session.get(Account, account_id)
    if account is None:
        raise BaselineOwnerError("the installing account does not exist; a baseline cannot name an unknown operator")
    if getattr(account, "kind", KIND_HUMAN) != KIND_HUMAN:
        raise BaselineOwnerError("a baseline must be accepted by a human operator, not a service principal")
    identity = (account.email or account.display_name or "").strip()
    if not identity:
        raise BaselineOwnerError("the installing account has no identity to snapshot")
    return account.id, identity


async def capture_baseline(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    install_id: uuid.UUID,
    findings: tuple[Finding, ...] | list[Finding],
    policy: LicencePolicy | None = None,
    accepted: bool,
    reason: str,
    now: datetime | None = None,
    expires_at: datetime | None = None,
) -> LicenceGateBaseline:
    """Capture the current blocking findings as accepted baseline waivers.

    ``accepted`` is the operator's explicit decision. When it is false, or the
    owner is not a real human account, this raises and writes NOTHING — the
    exception rolls back with the caller's transaction.
    """
    resolved_policy = policy or default_policy()
    captured_at = _as_utc(now) if now is not None else datetime.now(UTC)
    install = await _resolve_install(session, org_id=org_id, install_id=install_id)
    if install.created_by is None:
        raise BaselineOwnerError("the collection install records no operator, so no baseline can name an owner")
    owner_id, owner_identity = await _resolve_operator(session, install.created_by)
    specs = build_baseline_specs(
        findings,
        policy=resolved_policy,
        accepted=accepted,
        owner_account_id=owner_id,
        owner_identity=owner_identity,
        reason=reason,
        now=captured_at,
        expires_at=expires_at,
    )
    baseline_id = uuid.uuid4()
    baseline = LicenceGateBaseline(
        id=baseline_id,
        collection_install_id=install_id,
        accepted_by_account_id=owner_id,
        accepted_by_identity=owner_identity,
        accepted_at=captured_at,
        policy_version=resolved_policy.version,
        reason=reason.strip(),
        findings_hash=baseline_findings_hash(tuple(finding for finding in findings if finding.blocking)),
        waiver_count=len(specs),
    )
    session.add(baseline)
    for spec in specs:
        session.add(
            LicenceGateWaiver(
                id=uuid.uuid4(),
                baseline_id=baseline_id,
                collection_install_id=install_id,
                kind=KIND_BASELINE,
                finding_key=spec.finding_key,
                package_name=spec.package_name,
                licence=spec.licence,
                severity=spec.severity,
                rule=spec.rule,
                owner_account_id=spec.owner_account_id,
                owner_identity=spec.owner_identity,
                reason=spec.reason,
                created_at=spec.created_at,
                expires_at=spec.expires_at,
            )
        )
    await session.flush()
    return baseline


async def add_waiver(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    install_id: uuid.UUID,
    finding: Finding,
    owner_account_id: uuid.UUID,
    reason: str,
    expires_at: datetime,
    now: datetime | None = None,
) -> LicenceGateWaiver:
    """Create an explicit operator waiver for one finding.

    The owner is resolved to a real human account exactly like a baseline owner;
    an explicit waiver can never name a placeholder either.
    """
    created_at = _as_utc(now) if now is not None else datetime.now(UTC)
    if not reason or not reason.strip():
        raise BaselineError("a waiver requires a reason")
    if _as_utc(expires_at) <= created_at:
        raise BaselineError("a waiver expiry must be in the future")
    await _resolve_install(session, org_id=org_id, install_id=install_id)
    owner_id, owner_identity = await _resolve_operator(session, owner_account_id)
    waiver = LicenceGateWaiver(
        id=uuid.uuid4(),
        baseline_id=None,
        collection_install_id=install_id,
        kind="waiver",
        finding_key=finding.key,
        package_name=finding.package_name,
        licence=finding.licence,
        severity=finding.severity,
        rule=finding.rule,
        owner_account_id=owner_id,
        owner_identity=owner_identity,
        reason=reason.strip(),
        created_at=created_at,
        expires_at=_as_utc(expires_at),
    )
    session.add(waiver)
    await session.flush()
    return waiver


async def load_waiver_views(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    install_id: uuid.UUID,
) -> tuple[WaiverView, ...]:
    """Load every waiver for an install, after applying the tenant boundary."""
    await _resolve_install(session, org_id=org_id, install_id=install_id)
    stmt = select(LicenceGateWaiver).where(LicenceGateWaiver.collection_install_id == install_id)
    rows = (await session.execute(stmt)).scalars().all()
    return tuple(
        WaiverView(
            finding_key=row.finding_key,
            kind=row.kind,
            owner_account_id=str(row.owner_account_id),
            owner_identity=row.owner_identity,
            created_at=row.created_at,
            reason=row.reason,
            expires_at=row.expires_at,
        )
        for row in rows
    )


async def record_verdict(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    install_id: uuid.UUID,
    verdict: GateVerdict,
) -> LicenceGateVerdict:
    """Persist one verdict with the policy version that decided it."""
    await _resolve_install(session, org_id=org_id, install_id=install_id)
    row = LicenceGateVerdict(
        id=uuid.uuid4(),
        collection_install_id=install_id,
        policy_version=verdict.policy_version,
        verdict=verdict.verdict,
        verdict_hash=verdict.verdict_hash,
        blocking_count=verdict.counts["blocking"],
        waived_count=verdict.counts["waived"] + verdict.counts["baseline"],
        baseline_count=verdict.counts["baseline"],
        dependencies_count=verdict.counts["dependencies"],
        output_text=json.dumps(verdict.to_dict(), sort_keys=True, separators=(",", ":")),
    )
    session.add(row)
    await session.flush()
    return row


async def run_gate(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    install_id: uuid.UUID,
    manifests: Mapping[str, str],
    licence_inventory: Mapping[str, str] | None = None,
    policy: LicencePolicy | None = None,
    now: datetime | None = None,
) -> GateVerdict:
    """Scan, evaluate against the live waivers, record the verdict and return it."""
    resolved_policy = policy or default_policy()
    decided_at = _as_utc(now) if now is not None else datetime.now(UTC)
    dependencies: tuple[Dependency, ...] = collect_dependencies(manifests, licence_inventory=licence_inventory)
    waivers = await load_waiver_views(session, org_id=org_id, install_id=install_id)
    verdict = evaluate(dependencies, resolved_policy, waivers, now=decided_at)
    await record_verdict(session, org_id=org_id, install_id=install_id, verdict=verdict)
    return verdict


def baseline_output_section(verdict: GateVerdict) -> dict[str, Any]:
    """The first-run report section showing the accepted baseline.

    Kept as a small helper so the seeded summary prompt and any API consumer
    agree on where the baseline appears (top level, never buried in counts).
    """
    return {
        "baseline_count": verdict.counts["baseline"],
        "baseline": [finding.to_dict() for finding in verdict.baseline],
        "policy_version": verdict.policy_version,
    }
