"""Collect the product records a release-evidence manifest aggregates (FAR-2936).

These are the real records the product already holds, read under an explicit
organisation filter:

* the runs that served the release range's tickets (``runs.work_item_refs``),
  each referenced by the SHA-256 of the exact run/delivery record bytes that
  travel inside that run's already-signed pack (``run-record.json``);
* the check results recorded against those runs (``check_results``);
* the seam-scoped guardrail coverage statements persisted on each run
  (``runs.seam_coverage_json``) — a seam that was not ``enforced`` is a skipped
  check, recorded with its reason;
* every licence-gate waiver and baseline (``licence_gate_waivers``), with its
  owner identity and expiry, resolved under the organisation via its
  ``collection_install`` parent.

Where a signal is genuinely not recorded, the collector returns a
:class:`EvidenceGap` naming it rather than fabricating a value. It does not
infer intent or quality.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from farna.binding_snapshot.historical import load_run_binding_snapshots_in_session
from farna.core.binding_snapshot_render import render_binding_snapshot_payload
from farna.core.evidence_pack.manifest import sha256_hex
from farna.core.evidence_pack.run_record import encode_run_record
from farna.core.guardrails.coverage import SeamCoverageState, parse_seam_coverage
from farna.core.release_evidence.model import CheckOutcome, EvidenceGap, RunReference, SkippedCheck, WaiverRecord
from farna.core.run_field_provenance import serialize_run_agent_provenance
from farna.db.crud.observation_capture import CaptureDegradedSummary, summarize_capture_degradation_for_runs
from farna.db.models.check import Check
from farna.db.models.check_result import CheckResult
from farna.db.models.collection_install import CollectionInstall
from farna.db.models.licence_gate import LicenceGateWaiver
from farna.db.models.pipeline_snapshot import PipelineSnapshot
from farna.db.models.run import Run

__all__ = ["CollectedReleaseRecords", "collect_release_records"]

#: Honest gaps: signals a release auditor might expect that the product does not
#: record today. Named explicitly rather than left looking like a clean absence.
_GAP_CHECK_COVERAGE = EvidenceGap(
    "check_coverage",
    "Farna Control records the check outcomes that ran, not a per-run check coverage/skipped count; only executed outcomes are listed.",
)
_GAP_CI_CHECKS = EvidenceGap(
    "ci_checks",
    "Farna Control does not record code-host CI check results or skipped tests per run; they are not part of this manifest.",
)


@dataclass(frozen=True)
class CollectedReleaseRecords:
    """The product records collected for one release range."""

    runs: tuple[RunReference, ...]
    check_outcomes: tuple[CheckOutcome, ...]
    skipped_checks: tuple[SkippedCheck, ...]
    waivers: tuple[WaiverRecord, ...]
    gaps: tuple[EvidenceGap, ...]
    matched_tickets: tuple[str, ...]
    unmatched_tickets: tuple[str, ...]


def _as_utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _refs_of(value: Any) -> list[str]:
    """Every ``ref`` string on a ``work_item_refs`` JSON array."""
    if not isinstance(value, list):
        return []
    refs: list[str] = []
    for entry in value:
        if isinstance(entry, Mapping):
            ref = entry.get("ref")
            if isinstance(ref, str) and ref:
                refs.append(ref)
    return refs


async def _select_runs(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    ticket_set: set[str],
    explicit_run_ids: Sequence[uuid.UUID],
) -> tuple[list[tuple[Run, tuple[str, ...]]], set[str]]:
    """Select the runs in scope and the tickets their refs matched.

    Explicit run ids are authoritative when supplied (operators occasionally need
    to include a run whose refs predate work-item tracking). Otherwise a run is
    in scope when one of its ``work_item_refs`` names a ticket in the range.
    """
    if explicit_run_ids:
        stmt = select(Run).where(Run.organisation_id == org_id, Run.id.in_(list(explicit_run_ids)))
        rows = list((await session.execute(stmt)).scalars().all())
        return [(run, ()) for run in rows], set()

    stmt = select(Run).where(Run.organisation_id == org_id, Run.work_item_refs.isnot(None))
    rows = list((await session.execute(stmt)).scalars().all())
    selected: list[tuple[Run, tuple[str, ...]]] = []
    matched: set[str] = set()
    for run in rows:
        refs = tuple(sorted({ref for ref in _refs_of(run.work_item_refs) if ref in ticket_set}))
        if refs:
            selected.append((run, refs))
            matched.update(refs)
    return selected, matched


async def _load_run_snapshots(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    run_rows: Sequence[tuple[Run, tuple[str, ...]]],
) -> dict[uuid.UUID, PipelineSnapshot]:
    snapshot_ids = {run.snapshot_id for run, _refs in run_rows if run.snapshot_id is not None}
    if not snapshot_ids:
        return {}
    stmt = (
        select(PipelineSnapshot)
        .options(
            load_only(
                PipelineSnapshot.id,
                PipelineSnapshot.agent_pins_json,
                PipelineSnapshot.environment_profile_pins_json,
            )
        )
        .where(
            PipelineSnapshot.organisation_id == org_id,
            PipelineSnapshot.id.in_(list(snapshot_ids)),
        )
    )
    rows = (await session.execute(stmt)).scalars().all()
    return {row.id: row for row in rows if getattr(row, "id", None) is not None}


async def _load_check_outcomes(session: AsyncSession, *, org_id: uuid.UUID, run_ids: Sequence[uuid.UUID]) -> tuple[CheckOutcome, ...]:
    if not run_ids:
        return ()
    stmt = select(CheckResult, Check.check_type).join(Check, Check.id == CheckResult.check_id).where(CheckResult.organisation_id == org_id, CheckResult.run_id.in_(list(run_ids)))
    rows = (await session.execute(stmt)).all()
    return tuple(
        CheckOutcome(
            run_id=str(result.run_id) if result.run_id is not None else None,
            check_id=str(result.check_id),
            check_type=check_type,
            outcome=str(result.outcome),
            passed=bool(result.passed),
            score=result.score,
            error_code=result.error_code,
        )
        for result, check_type in rows
    )


async def _load_waivers(session: AsyncSession, *, org_id: uuid.UUID, now: datetime) -> tuple[WaiverRecord, ...]:
    """Load every licence-gate waiver/baseline for the organisation.

    The gate tables are children of ``collection_install``; resolving the org's
    installs first is what applies the tenant boundary (the same rule the gate's
    own helpers follow).
    """
    install_stmt = select(CollectionInstall.install_id).where(
        CollectionInstall.organisation_id == org_id,
        CollectionInstall.deleted_at.is_(None),
    )
    install_ids = list((await session.execute(install_stmt)).scalars().all())
    if not install_ids:
        return ()
    waiver_stmt = select(LicenceGateWaiver).where(LicenceGateWaiver.collection_install_id.in_(install_ids))
    rows = (await session.execute(waiver_stmt)).scalars().all()
    return tuple(
        WaiverRecord(
            finding_key=row.finding_key,
            package_name=row.package_name,
            licence=row.licence,
            severity=row.severity,
            kind=row.kind,
            owner_identity=row.owner_identity,
            reason=row.reason,
            expires_at=_as_utc(row.expires_at).isoformat(),
            expired=_as_utc(row.expires_at) <= now,
        )
        for row in rows
    )


def _skipped_checks_and_gaps(runs: Sequence[Run]) -> tuple[list[SkippedCheck], list[EvidenceGap]]:
    """Every seam not ``enforced`` becomes a skipped check; a NULL column a gap."""
    skipped: list[SkippedCheck] = []
    gaps: list[EvidenceGap] = []
    for run in runs:
        statements = parse_seam_coverage(run.seam_coverage_json)
        if statements is None:
            gaps.append(
                EvidenceGap(
                    "seam_coverage",
                    f"run {run.id} has no recorded seam coverage; its guardrail coverage is unknown.",
                )
            )
            continue
        for statement in statements:
            if statement.state == SeamCoverageState.ENFORCED:
                continue
            skipped.append(
                SkippedCheck(
                    scope="run",
                    run_id=str(run.id),
                    name=str(statement.seam),
                    state=str(statement.state.value),
                    reason=statement.reason,
                )
            )
    return skipped, gaps


def _record_ticket_linkage(gaps: list[EvidenceGap], *, ticket_set: set[str], matched: set[str], explicit_override: bool) -> list[str]:
    """Record the ticket-to-run linkage honestly; return the unmatched tickets.

    Range-based selection links tickets to runs through ``work_item_refs``, so a
    ticket no run carries is a real :class:`EvidenceGap`. An explicit
    ``--run-id`` selection is a deliberate caller choice that BYPASSES that
    linkage; reporting every range ticket as "unlinked" in that case would
    misdescribe the selection. Emit one explicit ``run_id_override`` note
    instead, so the manifest states what happened rather than implying runs are
    missing.
    """
    if explicit_override:
        gaps.append(
            EvidenceGap(
                "run_id_override",
                "ticket-to-run linking is bypassed: the caller selected runs explicitly, so range tickets are not expected to be carried by a run's work-item refs.",
            )
        )
        return []
    unmatched = sorted(ticket_set - matched)
    if unmatched:
        gaps.append(EvidenceGap("unlinked_tickets", "no run carries a work-item ref for: " + ", ".join(unmatched)))
    return unmatched


async def collect_release_records(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    tickets: Sequence[str],
    explicit_run_ids: Sequence[uuid.UUID] = (),
    now: datetime | None = None,
) -> CollectedReleaseRecords:
    """Collect every product record a release manifest covers.

    *tickets* are the ticket ids extracted from the release range's commits. A
    run is selected when its ``work_item_refs`` name one of them, unless
    *explicit_run_ids* is supplied.
    """
    resolved_now = _as_utc(now) if now is not None else datetime.now(UTC)
    ticket_set = set(tickets)
    run_rows, matched = await _select_runs(session, org_id=org_id, ticket_set=ticket_set, explicit_run_ids=explicit_run_ids)
    snapshots_by_id = await _load_run_snapshots(session, org_id=org_id, run_rows=run_rows)
    run_ids = [run.id for run, _refs in run_rows]
    snapshots_by_run = await load_run_binding_snapshots_in_session(session, org_id=org_id, run_ids=run_ids)
    capture_degradations = await summarize_capture_degradation_for_runs(session, run_ids=run_ids)
    run_references: list[RunReference] = []
    for run, refs in run_rows:
        # The release manifest names the SHA-256 of the exact run-record.json
        # bytes the evidence pack signs. The pack includes the frozen binding
        # snapshot when the run has one (SNAP-02), rendered and masked by the
        # same helpers, and the capture-degraded marker when the run has a
        # degraded capture row (OBS-07); mirror all of it here so the digest
        # matches the signed bytes.
        snapshots = snapshots_by_run.get(run.id)
        binding_snapshot = render_binding_snapshot_payload(snapshots)
        capture_degradation = capture_degradations.get(run.id, CaptureDegradedSummary())
        run_references.append(
            RunReference(
                run_id=str(run.id),
                run_number=run.run_number,
                status=run.status,
                record_sha256=sha256_hex(
                    encode_run_record(
                        run,
                        agent_provenance=serialize_run_agent_provenance(snapshots_by_id.get(run.snapshot_id), run=run),
                        binding_snapshot=binding_snapshot,
                        capture_degraded=capture_degradation.capture_degraded,
                        degraded_capture_count=capture_degradation.degraded_capture_count,
                        degraded_capture_classes=capture_degradation.degraded_capture_classes,
                    )
                ),
                matched_refs=refs,
                capture_degraded=capture_degradation.capture_degraded,
                degraded_capture_count=capture_degradation.degraded_capture_count,
                degraded_capture_classes=capture_degradation.degraded_capture_classes,
            )
        )
    runs = tuple(run_references)
    check_outcomes = await _load_check_outcomes(session, org_id=org_id, run_ids=run_ids)
    skipped_checks, gaps = _skipped_checks_and_gaps([run for run, _refs in run_rows])
    gaps.extend([_GAP_CHECK_COVERAGE, _GAP_CI_CHECKS])
    unmatched = _record_ticket_linkage(gaps, ticket_set=ticket_set, matched=matched, explicit_override=bool(explicit_run_ids))
    if not runs:
        gaps.append(EvidenceGap("release_runs", "no run in the organisation matched the release range's tickets"))
    waivers = await _load_waivers(session, org_id=org_id, now=resolved_now)
    return CollectedReleaseRecords(
        runs=runs,
        check_outcomes=check_outcomes,
        skipped_checks=tuple(skipped_checks),
        waivers=waivers,
        gaps=tuple(gaps),
        matched_tickets=tuple(sorted(matched)),
        unmatched_tickets=tuple(unmatched),
    )
