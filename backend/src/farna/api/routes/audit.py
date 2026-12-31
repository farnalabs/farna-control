"""Audit chain verification, browsing, and export API."""

from __future__ import annotations

import csv
import io
import json
import logging
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Any
from uuid import UUID as _UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel
from sqlalchemy.exc import ProgrammingError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import load_only
from starlette.responses import StreamingResponse

from farna.api.constants import MSG_FEATURE_NOT_AVAILABLE, MSG_INTERNAL_SERVER_ERROR
from farna.api.db_error_handling import (
    handle_db_errors,
    prime_stream,
    raise_session_contract_error,
    reemit_primed_stream,
)
from farna.api.dependencies import (
    get_db_session,
    get_or_create_engine,
    require_entitlement,
    require_permission,
)
from farna.api.pagination_params import validate_page
from farna.auth.jwt import TenantPrincipal
from farna.binding_snapshot.historical import load_run_binding_snapshot_in_session
from farna.core.audit_logger import (
    SCAN_CSV_COLUMNS,
    SCAN_KEYSET_PAGE_SIZE,
    export_chain,
    get_audit_events_batch,
    list_audit_events,
    stream_export_chain,
    verify_chain,
)
from farna.core.audit_logger.continuity import evaluate_chain_continuity
from farna.core.binding_snapshot_render import render_binding_snapshot_payload
from farna.core.evidence_pack import (
    EvidenceSigningError,
    build_evidence_pack,
    configured_public_key_pem,
    key_fingerprint,
)
from farna.core.evidence_pack.canonical import canonical_json_bytes
from farna.core.evidence_pack.manifest import RUN_RECORD_FILE
from farna.core.evidence_pack.redaction import (
    CAPTURE_DEGRADED_EXCLUSION_NOTE,
    PACK_EXCLUDED_FIELDS,
    PACK_REDACTION_CLASSES,
    build_exclusion_manifest,
    build_redaction_descriptor,
    redact_event_payloads,
    redact_run_record,
)
from farna.core.evidence_pack.run_record import build_run_record, encode_run_record
from farna.core.evidence_pack.truncation import EventRetainer
from farna.core.evidence_redaction import REDACTED_SENTINEL
from farna.core.run_field_provenance import serialize_run_agent_provenance
from farna.db.background import apply_background_grant
from farna.db.crud.observation_capture import CaptureDegradedSummary, summarize_run_capture_degradation
from farna.db.models.pipeline_snapshot import PipelineSnapshot
from farna.db.models.run import Run
from farna.db.rls import set_rls_org
from farna.settings import Settings, get_settings

_CODE_AUDIT_MANAGE = "audit.manage"
_MSG_DATABASE_CONNECTION_FAILED_PLEASE = "Database connection failed. Please try again."
_SCAN_NDJSON_MEDIA_TYPE = "application/x-ndjson"

#: Upper bound on the events embedded in one evidence pack - the same 10,000
#: ceiling ``verify_chain`` applies. A run that exceeds it keeps its NEWEST
#: events and, by type, its terminal decision events. That pin is dormant until
#: FAR-3152 (in review) lands ``hitl.gate_decided``; once it does, pinned
#: decisions are retained first and the newest of them are kept if they alone
#: exceed the cap. The signed manifest's ``truncation`` descriptor states what
#: was dropped and the anchor the retained segment verifies from (FAR-3161).
_EVIDENCE_PACK_MAX_EVENTS = 10000

_DESC_ACTOR_USER_ID = "Filter by actor user ID"
_DESC_START_DATE = "Filter by start date (ISO 8601)"
_DESC_END_DATE = "Filter by end date (ISO 8601)"
_DESC_PRINCIPAL_KIND = "Filter by acting principal kind (human/service)"
_AUDIT_EVIDENCE_ENTITLEMENT = "audit_evidence"
_LIST_AUDIT_EVENTS_ENDPOINT = "audit.list_audit_events_endpoint"
_VERIFY_CHAIN_ENDPOINT = "audit.verify_chain_endpoint"
_ALIAS_USER_ID = "user_id"
_ALIAS_ENTITY_TYPE = "entity_type"


def _invalid_user_id_detail(actor_user_id: str) -> str:
    return f"Invalid user_id format: {actor_user_id!r}. Must be a valid UUID."


_PRINCIPAL_KIND_PATTERN = "^(human|service)$"


_log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/admin/audit", tags=["audit"])


class BatchDetailRequest(BaseModel):
    event_ids: list[str]


class EvidencePackResponse(BaseModel):
    pack_version: str
    manifest: dict[str, Any]
    signature: dict[str, Any]
    verification_key: dict[str, Any]
    files: dict[str, dict[str, Any]]


class EvidenceVerificationKeyResponse(BaseModel):
    algorithm: str
    public_key_pem: str
    key_id: str


@router.get("", dependencies=[require_entitlement(_AUDIT_EVIDENCE_ENTITLEMENT)])
@handle_db_errors(_LIST_AUDIT_EVENTS_ENDPOINT)
async def list_audit_events_endpoint(
    cursor: str | None = Query(None, max_length=256, description="Cursor: JSON {c:created_at, i:id}"),
    limit: int = Query(50, ge=1, le=200, description="Number of events per page"),
    event_type: str | None = Query(None, max_length=64, description="Filter by event type (action_type)"),
    actor_user_id: str | None = Query(None, max_length=64, alias=_ALIAS_USER_ID, description=_DESC_ACTOR_USER_ID),
    resource_type: str | None = Query(
        None,
        max_length=64,
        alias=_ALIAS_ENTITY_TYPE,
        description="Filter by resource type (entity_type)",
    ),
    from_date: datetime | None = Query(None, alias="from_date", description=_DESC_START_DATE),
    to_date: datetime | None = Query(None, alias="to_date", description=_DESC_END_DATE),
    principal_kind: str | None = Query(None, pattern=_PRINCIPAL_KIND_PATTERN, description=_DESC_PRINCIPAL_KIND),
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_AUDIT_MANAGE),
) -> dict[str, object]:
    """List audit events with cursor pagination and filters.

    Supports filtering by event_type (action_type), user_id (actor_user_id),
    entity_type (resource_type), from_date, to_date, principal_kind.
    """
    actor_uid = None
    if actor_user_id:
        try:
            actor_uid = _UUID(actor_user_id)
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=_invalid_user_id_detail(actor_user_id),
            ) from None
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            result = await list_audit_events(
                session,
                principal.organisation_id,
                cursor=cursor,
                limit=limit,
                event_type=event_type,
                actor_user_id=actor_uid,
                resource_type=resource_type,
                from_date=from_date,
                to_date=to_date,
                principal_kind=principal_kind,
            )
    except ProgrammingError:
        _log.exception(_LIST_AUDIT_EVENTS_ENDPOINT)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_FEATURE_NOT_AVAILABLE,
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, _LIST_AUDIT_EVENTS_ENDPOINT)
        _log.exception("list_audit_events: database error")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=_MSG_DATABASE_CONNECTION_FAILED_PLEASE,
        ) from None
    except HTTPException:
        raise
    except Exception:
        _log.exception("Unexpected error in list_audit_events_endpoint")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=MSG_INTERNAL_SERVER_ERROR,
        ) from None
    return result


# FAR-1472 exemption (read-only POST): reads a batch of audit events by id and
# writes nothing, so chaining an audit event per lookup would only add noise to
# the append-only chain. Deliberately left in audit_coverage_baseline.txt.
@router.post("/batch-detail", dependencies=[require_entitlement(_AUDIT_EVIDENCE_ENTITLEMENT)])
async def batch_detail_endpoint(
    req: BatchDetailRequest,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_AUDIT_MANAGE),
) -> list[dict[str, object]]:
    """Return full details for a batch of audit event IDs."""
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            result = await get_audit_events_batch(
                session,
                principal.organisation_id,
                req.event_ids,
            )
    except ProgrammingError:
        _log.exception("audit.batch_detail_endpoint")
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_FEATURE_NOT_AVAILABLE,
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, "audit.batch_detail_endpoint")
        _log.exception("batch_detail: database error")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=_MSG_DATABASE_CONNECTION_FAILED_PLEASE,
        ) from None
    except HTTPException:
        raise
    except Exception:
        _log.exception("Unexpected error in batch_detail_endpoint")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=MSG_INTERNAL_SERVER_ERROR,
        ) from None
    return result


@router.get("/verify")
@handle_db_errors(_VERIFY_CHAIN_ENDPOINT)
async def verify_chain_endpoint(
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_AUDIT_MANAGE),
) -> dict[str, object]:
    """Verify the cryptographic integrity of the org's audit chain.

    The response keeps the original verify keys (``valid``, ``total_events``,
    ``checked_events``, ...) and adds an additive ``continuity`` block
    — FAR-1465: chain liveness/continuity status, last verified / last event /
    continuous-since timestamps, and any detected gap. The chain is recomputed
    once and the continuity evaluator reuses that result.
    """
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            result = await verify_chain(session, principal.organisation_id)
            continuity = await evaluate_chain_continuity(
                session,
                principal.organisation_id,
                verify_result=result,
            )
            result = {**result, "continuity": continuity}
    except ProgrammingError:
        _log.exception(_VERIFY_CHAIN_ENDPOINT)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_FEATURE_NOT_AVAILABLE,
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, _VERIFY_CHAIN_ENDPOINT)
        _log.exception("verify_chain: database error")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=_MSG_DATABASE_CONNECTION_FAILED_PLEASE,
        ) from None
    except HTTPException:
        raise
    except Exception:
        _log.exception("Unexpected error in verify_chain_endpoint")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=MSG_INTERNAL_SERVER_ERROR,
        ) from None
    return result


@router.get("/export", dependencies=[require_entitlement(_AUDIT_EVIDENCE_ENTITLEMENT)])
async def export_chain_endpoint(
    page: int = Query(1, ge=1),
    page_size: int = Query(100, ge=1, le=1000),
    event_type: str | None = Query(None, max_length=64, description="Filter by event type"),
    actor_user_id: str | None = Query(None, max_length=64, alias=_ALIAS_USER_ID, description=_DESC_ACTOR_USER_ID),
    resource_type: str | None = Query(None, max_length=64, alias=_ALIAS_ENTITY_TYPE, description="Filter by resource type"),
    from_date: datetime | None = Query(None, description=_DESC_START_DATE),
    to_date: datetime | None = Query(None, description=_DESC_END_DATE),
    principal_kind: str | None = Query(None, pattern=_PRINCIPAL_KIND_PATTERN, description=_DESC_PRINCIPAL_KIND),
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_AUDIT_MANAGE),
) -> dict[str, object]:
    """Export audit events as paginated JSON with optional filters."""
    validate_page(page)
    actor_uid = None
    if actor_user_id:
        try:
            actor_uid = _UUID(actor_user_id)
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=_invalid_user_id_detail(actor_user_id),
            ) from None
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            result = await export_chain(
                session,
                principal.organisation_id,
                page=page,
                page_size=page_size,
                event_type=event_type,
                actor_user_id=actor_uid,
                resource_type=resource_type,
                from_date=from_date,
                to_date=to_date,
                principal_kind=principal_kind,
            )
    except ProgrammingError:
        _log.exception("audit.export_chain_endpoint")
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_FEATURE_NOT_AVAILABLE,
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, "audit.export_chain_endpoint")
        _log.exception("export_chain: database error")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=_MSG_DATABASE_CONNECTION_FAILED_PLEASE,
        ) from None
    except HTTPException:
        raise
    except Exception:
        _log.exception("Unexpected error in export_chain_endpoint")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=MSG_INTERNAL_SERVER_ERROR,
        ) from None
    return result


def _audit_session_factory(settings: Settings) -> async_sessionmaker[AsyncSession]:
    """Dedicated sessionmaker over the EXISTING shared engine (autobegin=False)."""
    return async_sessionmaker(get_or_create_engine(settings), expire_on_commit=False, autobegin=False)


def _csv_stream_line(*, header: bool, item: dict[str, Any] | None = None) -> str:
    """One properly-quoted CSV line for the scan stream (header xor row)."""
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    if header:
        writer.writerow(list(SCAN_CSV_COLUMNS))
    elif item is not None:
        writer.writerow([item.get(name, "") for name in SCAN_CSV_COLUMNS])
    return buffer.getvalue()


async def _scan_body(
    stream: AsyncIterator[dict[str, Any]],
    *,
    first: dict[str, Any] | None,
    format: str,
) -> AsyncIterator[str]:
    """Chunk the primed scan generator into the wire format (NDJSON or CSV).

    A thin format adapter over the shared
    :func:`farna.api.db_error_handling.reemit_primed_stream` — the
    first-item-then-the-rest loop lives in ONE place for all three streaming
    exports. ``first`` is the row already fetched by the route to surface
    pre-stream errors (validation/permission/database) as a proper HTTP status;
    it is re-emitted here so no event is lost.
    """
    body = reemit_primed_stream(stream, first, lambda item: _csv_stream_line(header=False, item=item), header=_csv_stream_line(header=True)) if format == "csv" else reemit_primed_stream(stream, first, lambda item: json.dumps(item) + "\n")
    async for chunk in body:
        yield chunk


@router.get("/scan", dependencies=[require_entitlement(_AUDIT_EVIDENCE_ENTITLEMENT)])
async def scan_chain_endpoint(
    format: str = Query("json", pattern="^(json|csv)$"),
    event_type: str | None = Query(None, max_length=64, description="Filter by event type"),
    actor_user_id: str | None = Query(None, max_length=64, alias=_ALIAS_USER_ID, description=_DESC_ACTOR_USER_ID),
    resource_type: str | None = Query(None, max_length=64, alias=_ALIAS_ENTITY_TYPE, description="Filter by resource type"),
    from_date: datetime | None = Query(None, description=_DESC_START_DATE),
    to_date: datetime | None = Query(None, description=_DESC_END_DATE),
    principal_kind: str | None = Query(None, pattern=_PRINCIPAL_KIND_PATTERN, description=_DESC_PRINCIPAL_KIND),
    settings: Settings = Depends(get_settings),
    principal: TenantPrincipal = require_permission(_CODE_AUDIT_MANAGE),
) -> Response:
    """Server-side scan export: stream the WHOLE org audit chain in ONE response.

    The deferral companion to ``/export``: the same typed filters, org-scoped
    RLS and ``audit_viewer`` + ``audit.manage`` gates, but no ``page`` /
    ``page_size`` pagination — the server keyset-paginates internally over the
    stable ``(created_at, id)`` order in fixed batches, so memory stays bounded
    for any org size while the client receives the entire result as a single
    streaming body. ``format=json`` (default) is NDJSON (one audit event per
    line); ``format=csv`` is a Content-Disposition CSV attachment with the
    scan columns.
    """
    actor_uid = None
    if actor_user_id:
        try:
            actor_uid = _UUID(actor_user_id)
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=_invalid_user_id_detail(actor_user_id),
            ) from None
    stream = stream_export_chain(
        factory=_audit_session_factory(settings),
        org_id=principal.organisation_id,
        event_type=event_type,
        actor_user_id=actor_uid,
        resource_type=resource_type,
        from_date=from_date,
        to_date=to_date,
        principal_kind=principal_kind,
        page_size=SCAN_KEYSET_PAGE_SIZE,
    )
    # Prime the generator so the RLS write and the first keyset page surface
    # pre-stream DB errors as a proper HTTP status BEFORE the response starts —
    # routed through the shared classifier (409/422/501/503/re-raise), not a
    # hand-rolled subset.
    first = await prime_stream(stream, "audit.scan_chain_endpoint")

    body = _scan_body(stream, first=first, format=format)
    if format == "csv":
        return StreamingResponse(
            body,
            media_type="text/csv",
            headers={"Content-Disposition": 'attachment; filename="audit-scan.csv"'},
        )
    return StreamingResponse(body, media_type=_SCAN_NDJSON_MEDIA_TYPE)


def _parse_run_id(run_id: str | None) -> _UUID:
    """Resolve the required run id, rejecting a missing or malformed value."""
    if not run_id:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="A run_id is required: the evidence pack is scoped to a single run.",
        )
    try:
        return _UUID(run_id)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Invalid run_id format: {run_id!r}. Must be a valid UUID.",
        ) from None


async def _collect_pack_events(settings: Settings, org_id: _UUID, run_id: _UUID) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """Collect ONE run's audit events for a pack, capped at the verify ceiling.

    FAR-2903: the pack is scoped to a single run, so this streams only the events
    whose resource is that run (``resource_type="run"``) and never the wider org
    chain. FAR-3161: the events arrive in ascending ``(created_at, id)`` order, so
    the retainer keeps the NEWEST events instead of the oldest. Terminal decision
    events (``hitl.gate_decided``) are retained by type, with the remaining budget
    filled from the newest events; if pinned decisions alone exceed the cap the
    newest of them are kept. That pin is dormant until FAR-3152 (in review) lands
    the event type. Returns ``(events, truncation_descriptor_or_None)``: the
    descriptor states which end was dropped and the anchor the retained segment
    verifies from, and is ``None`` when the run fits inside the cap (so an
    under-cap pack's manifest is unchanged). Memory stays bounded: only a
    ``_EVIDENCE_PACK_MAX_EVENTS`` window plus the terminal decisions are held.
    The full run-scoped stream is read (not short-circuited at the cap) so the
    descriptor reports the exact number of dropped events; a run's audit-event
    count is small even when it crosses the cap.
    """
    retainer = EventRetainer(max_events=_EVIDENCE_PACK_MAX_EVENTS)
    run_key = str(run_id)
    stream = stream_export_chain(
        factory=_audit_session_factory(settings),
        org_id=org_id,
        resource_type="run",
        resource_id=run_id,
        page_size=SCAN_KEYSET_PAGE_SIZE,
    )
    async for event in stream:
        # Defensive re-scope: never let a wider stream leak another run's events
        # into a single-run pack, even if the query filter is bypassed.
        if event.get("resource_type") != "run" or event.get("resource_id") != run_key:
            continue
        retainer.add(event)
    return retainer.finish()


async def _load_run_record_source(settings: Settings, org_id: _UUID, run_id: _UUID) -> tuple[Run, PipelineSnapshot | None, dict[str, Any] | None, CaptureDegradedSummary]:
    """Load one run row, its pipeline snapshot and its minted binding snapshot.

    Shared by the complete and the redacted run-record builders so the DB read
    and the 404-for-a-missing-run rule live in ONE place. The record is read
    under the background grant (org scope, then the execution-context arm): the
    dedicated audit session carries no end-user identity, so an org-only grant
    would read the team-scoped run row team-blind and return zero rows. A run
    that does not exist in this organisation is a 404, never a pack with a silent
    gap.

    The binding snapshot (SNAP-02) is read ONLY from the immutable
    ``run_binding_snapshots`` rows — never a live adapter, binding or
    configuration row, and never minted on this read path.

    The capture-degraded summary is derived from the run's existing
    ``observation_captures.capture_degraded`` rows (OBS-03/OBS-07) in the same
    transaction, so the signed run record and its exclusion manifest report the
    same degraded state as the run detail record.
    """
    factory = _audit_session_factory(settings)
    async with factory() as session, session.begin():
        await apply_background_grant(session, org_id)
        run = await session.get(Run, run_id)
        if run is None or run.organisation_id != org_id:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Run {run_id} was not found in this organisation.",
            )
        snapshot: PipelineSnapshot | None = None
        snapshot_id = getattr(run, "snapshot_id", None)
        if snapshot_id is not None:
            candidate = await session.get(
                PipelineSnapshot,
                snapshot_id,
                options=[
                    load_only(
                        PipelineSnapshot.id,
                        PipelineSnapshot.organisation_id,
                        PipelineSnapshot.agent_pins_json,
                        PipelineSnapshot.environment_profile_pins_json,
                    )
                ],
            )
            if isinstance(candidate, PipelineSnapshot) and candidate.organisation_id == org_id:
                snapshot = candidate
        snapshots = await load_run_binding_snapshot_in_session(session, org_id=org_id, run_id=run_id)
        capture_degradation = await summarize_run_capture_degradation(session, run_id=run_id)
        return run, snapshot, render_binding_snapshot_payload(snapshots), capture_degradation


async def _build_run_record_extra_files(settings: Settings, org_id: _UUID, run_id: _UUID) -> tuple[dict[str, bytes], CaptureDegradedSummary]:
    """Load the run's delivery record as a signed ``extra_files`` entry (FAR-2814).

    The pack is scoped to one run, so the run's own status/timing/cost/error and
    delivery determination travel with the audit chain: an offline auditor sees
    the outcome the events describe, covered by the same manifest signature.
    The frozen binding snapshot values (SNAP-02) ride the same signed record.
    A capture-degraded run (OBS-07) also carries its existing capture-degraded
    marker in the record; the derived summary is returned so the caller can note
    the degraded state in the signed exclusion manifest.
    """
    run, snapshot, binding_snapshot, capture_degradation = await _load_run_record_source(settings, org_id, run_id)
    agent_provenance = serialize_run_agent_provenance(snapshot, run=run)
    extra_files = {
        RUN_RECORD_FILE: encode_run_record(
            run,
            agent_provenance=agent_provenance,
            binding_snapshot=binding_snapshot,
            capture_degraded=capture_degradation.capture_degraded,
            degraded_capture_count=capture_degradation.degraded_capture_count,
            degraded_capture_classes=capture_degradation.degraded_capture_classes,
        )
    }
    return extra_files, capture_degradation


async def _build_redacted_run_record_extra_files(settings: Settings, org_id: _UUID, run_id: _UUID, classes: frozenset[str]) -> tuple[dict[str, bytes], set[str], CaptureDegradedSummary]:
    """Load the run record, redact it under the pack rule set, and encode it.

    Returns the redacted record as the ``run-record.json`` extra file, the set
    of field names replaced, and the run's capture-degraded summary, so the
    caller can fold the redaction fields into the signed ``redaction``
    descriptor and note any capture-degraded state in the exclusion manifest.
    Uses the SAME any-depth walk as the event-payload redaction.
    """
    run, snapshot, binding_snapshot, capture_degradation = await _load_run_record_source(settings, org_id, run_id)
    record = build_run_record(
        run,
        agent_provenance=serialize_run_agent_provenance(snapshot, run=run),
        binding_snapshot=binding_snapshot,
        capture_degraded=capture_degradation.capture_degraded,
        degraded_capture_count=capture_degradation.degraded_capture_count,
        degraded_capture_classes=capture_degradation.degraded_capture_classes,
    )
    redacted, redacted_fields = redact_run_record(record, classes)
    return {RUN_RECORD_FILE: canonical_json_bytes(redacted)}, redacted_fields, capture_degradation


# FAR-2903: a single run's signed, offline-verifiable pack is run-level truth and
# is therefore available on EVERY tier, Community included. It keeps the existing
# ``audit.manage`` permission (the same audit read gate the rest of this router
# uses) — removing the entitlement widens no role. The ``audit_evidence``
# entitlement now gates the multi-run ESTATE only (compliance evidence index,
# long-term retention, cross-run chaining, assembled compliance packs), which
# remains on the list/batch-detail/export/scan routes below.
#
# The pack is scoped to exactly one run's events. ``run_id`` is therefore
# required: without it the route would export the whole org chain, which is the
# multi-run estate the entitlement still gates.
_EVIDENCE_PACK_REDACT_DESCRIPTION = "Redact the evidence key vocabulary (sensitive_output/internal_metadata) plus actor_display_name, error_detail, delivered_pr_urls and exporter_identity before signing; the pack is signed over redacted artefacts with a signed exclusion manifest."


@router.get("/evidence-pack", response_model=EvidencePackResponse)
async def evidence_pack_endpoint(
    run_id: str = Query(..., max_length=128, description="Run id whose signed evidence pack to export"),
    redact: bool = Query(False, description=_EVIDENCE_PACK_REDACT_DESCRIPTION),
    settings: Settings = Depends(get_settings),
    principal: TenantPrincipal = require_permission(_CODE_AUDIT_MANAGE),
) -> dict[str, object]:
    """Build and sign the offline-verifiable evidence pack for ONE run.

    The response is a self-contained artefact (signed manifest + Ed25519
    signature + published verification key + file bytes) that a third party can
    verify with nothing but this body and the pre-published public key. The pack
    contains only the named run's audit events plus that run's own delivery
    record (``run-record.json``); the wider org chain stays behind the
    ``audit_evidence`` entitlement on the list/export/scan routes.

    ``redact=true`` is an explicit opt-in: the event payloads and the
    run record are redacted BEFORE signing, the chain is recomputed over the
    redacted events, and the signed manifest carries a ``redaction`` descriptor
    plus a signed ``exclusion_manifest`` enumerating the redacted fields and the
    run-record fields the exporter omits. The pack is therefore signed over
    redacted-derived artefacts only and still verifies VALID offline; it proves
    the integrity of the redacted set and its chain, not linkage to the
    unredacted source.

    A run whose scrub failed is capture-degraded (OBS-07): its run record and
    signed manifest carry the ``capture_degraded`` marker and the degraded note,
    and a redacted pack's signed ``exclusion_manifest`` additionally notes the
    degraded state. Such a record is never presented as complete. An ordinary
    run's default ``redact=false`` path is otherwise unchanged.
    """
    run_uuid = _parse_run_id(run_id)
    try:
        # ``redact is True`` rather than plain truthiness: when the handler is
        # called directly (unit tests) an omitted argument keeps the ``Query``
        # marker object as its default, which is truthy — that must read as the
        # documented default (False, ordinary complete pack unless degraded). FastAPI resolves a real bool
        # on the routed path.
        if redact is True:
            extra_files, record_fields, capture_degradation = await _build_redacted_run_record_extra_files(settings, principal.organisation_id, run_uuid, frozenset(PACK_REDACTION_CLASSES))
            raw_events, truncation = await _collect_pack_events(settings, principal.organisation_id, run_uuid)
            events, redacted_event_count, event_fields = redact_event_payloads(raw_events, frozenset(PACK_REDACTION_CLASSES))
            redacted_fields = event_fields | record_fields | {"exporter_identity"}
            descriptor = build_redaction_descriptor(PACK_REDACTION_CLASSES, redacted_fields, redacted_event_count)
            exclusion_manifest = build_exclusion_manifest(
                redacted_fields=redacted_fields,
                excluded_fields=set(PACK_EXCLUDED_FIELDS),
                redacted_event_count=redacted_event_count,
                capture_degraded=capture_degradation.capture_degraded,
                degraded_capture_count=capture_degradation.degraded_capture_count,
                degraded_capture_classes=capture_degradation.degraded_capture_classes,
            )
            pack = build_evidence_pack(
                organisation_id=str(principal.organisation_id),
                events=events,
                extra_files=extra_files,
                run_ids=[str(run_uuid)],
                exporter_identity=REDACTED_SENTINEL,
                truncated=truncation is not None,
                truncation=truncation,
                redaction=descriptor,
                exclusion_manifest=exclusion_manifest,
                capture_degraded=capture_degradation.capture_degraded,
                capture_degraded_note=CAPTURE_DEGRADED_EXCLUSION_NOTE if capture_degradation.capture_degraded else None,
                scope="run",
            )
        else:
            extra_files, capture_degradation = await _build_run_record_extra_files(settings, principal.organisation_id, run_uuid)
            events, truncation = await _collect_pack_events(settings, principal.organisation_id, run_uuid)
            pack = build_evidence_pack(
                organisation_id=str(principal.organisation_id),
                events=events,
                extra_files=extra_files,
                run_ids=[str(run_uuid)],
                truncated=truncation is not None,
                truncation=truncation,
                capture_degraded=capture_degradation.capture_degraded,
                capture_degraded_note=CAPTURE_DEGRADED_EXCLUSION_NOTE if capture_degradation.capture_degraded else None,
                scope="run",
            )
    except EvidenceSigningError as exc:
        _log.warning("audit.evidence_pack_endpoint.signing_unavailable")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from None
    except ProgrammingError:
        _log.exception("audit.evidence_pack_endpoint")
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_FEATURE_NOT_AVAILABLE,
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, "audit.evidence_pack_endpoint")
        _log.exception("evidence_pack_endpoint: database error")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=_MSG_DATABASE_CONNECTION_FAILED_PLEASE,
        ) from None
    except HTTPException:
        raise
    except Exception:
        _log.exception("Unexpected error in evidence_pack_endpoint")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=MSG_INTERNAL_SERVER_ERROR,
        ) from None
    return pack


# FAR-2903: publishing the PUBLIC verification key for a run-level pack is part of
# the Community single-run export surface. The existing ``audit.manage`` permission
# is retained (it gates the audit reads this key serves); only the commercial
# ``audit_evidence`` entitlement is dropped.
@router.get(
    "/verification-key",
    dependencies=[require_permission(_CODE_AUDIT_MANAGE)],
    response_model=EvidenceVerificationKeyResponse,
    # FAR-2992: an instance with no signing key configured returns 404, not a
    # 5xx. Declare that status (and its RFC 9457 body) so the OpenAPI document
    # and the generated frontend type state the same contract the handler does.
    responses={
        404: {
            "description": "This instance has no evidence signing key configured, so it publishes no verification key.",
            "content": {"application/json": {"schema": {"$ref": "#/components/schemas/ProblemDetail"}}},
        },
    },
)
async def verification_key_endpoint() -> dict[str, object]:
    """Publish the org's Ed25519 evidence verification key (public, not secret).

    An external auditor can fetch this once and verify any evidence pack the
    org exports; the key is also embedded in every pack as an artefact.
    """
    try:
        public_key_pem = configured_public_key_pem()
    except EvidenceSigningError as exc:
        # FAR-2992: "this instance has no signing key configured" is NOT a
        # database/service outage — it is a stable configuration state, and a
        # 503 for a well-formed authenticated GET reads as an outage (and is a
        # release-blocking fuzz finding). The key resource simply does not exist
        # on an instance that cannot sign evidence, so answer 404 with its own
        # machine-readable ``code`` — distinguishable from both a caller error
        # and a missing route, and never a 5xx.
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "error": "evidence_signing_not_configured",
                "detail": (f"This instance does not publish an evidence verification key because no signing key is configured. {exc}"),
            },
        ) from None
    return {
        "algorithm": "ed25519",
        "public_key_pem": public_key_pem,
        "key_id": key_fingerprint(public_key_pem),
    }
