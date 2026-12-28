"""Detection-only hook and projected-rule outputs read surface (FLOOR-03).

In-harness hooks and projected rule files are detection or reported data only.
They are never sold, audited or tested as prevention. This
route serves the outputs recorded for one run with reported provenance naming
the author and the canonical detection-only label on every item and on the
response envelope.

Endpoints
---------
GET /api/v1/runs/{run_id}/detection-only-outputs
    List the run's recorded hook and projected-rule outputs.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException
from fastapi import status as http_status  # nosemgrep: loopvar-shadows-import
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from farna.api.constants import MSG_RUN_NOT_FOUND
from farna.api.db_error_handling import handle_db_errors
from farna.api.dependencies import get_db_session, require_permission_any_credential
from farna.api.run_scope import load_run_in_scope
from farna.auth.dependencies import apply_principal_credential_scope
from farna.auth.jwt import TenantPrincipal
from farna.db.crud.detection_only import list_detection_only_outputs
from farna.db.rls import set_rls_org, set_rls_user_context
from farna.detection_only import (
    DETECTION_ONLY_DISCLOSURE,
    DetectionOnlyContractError,
    DetectionSourceKind,
    assert_detection_only_evidence,
)
from farna.provenance_classes import ProvenanceClass

DetectionOnlyLabel = Literal["detection-only"]
_DETECTION_ONLY_LABEL: DetectionOnlyLabel = "detection-only"

router = APIRouter(prefix="/api/v1", tags=[_DETECTION_ONLY_LABEL])

_CODE_DETECTION_ONLY_LIST = "runs.detection_only_outputs"


class DetectionOnlyOutputItem(BaseModel):
    """One recorded hook or projected-rule output, labelled detection-only."""

    id: uuid.UUID
    run_id: uuid.UUID
    source_kind: DetectionSourceKind
    source_name: str
    output: dict[str, Any]
    summary: str | None = None
    author: str
    provenance_class: Literal[ProvenanceClass.REPORTED] = ProvenanceClass.REPORTED
    detection_only: Literal[True] = True
    label: DetectionOnlyLabel = _DETECTION_ONLY_LABEL
    recorded_at: datetime


class DetectionOnlyOutputsResponse(BaseModel):
    """The run's detection-only outputs with the reported-provenance label."""

    run_id: uuid.UUID
    detection_only: Literal[True] = True
    label: DetectionOnlyLabel = _DETECTION_ONLY_LABEL
    provenance_class: Literal[ProvenanceClass.REPORTED] = ProvenanceClass.REPORTED
    disclosure: str = Field(default=DETECTION_ONLY_DISCLOSURE)
    outputs: list[DetectionOnlyOutputItem] = Field(default_factory=list)


@router.get("/runs/{run_id}/detection-only-outputs")
@handle_db_errors(_CODE_DETECTION_ONLY_LIST)
async def list_detection_only_outputs_endpoint(
    run_id: uuid.UUID,
    session: Annotated[AsyncSession, Depends(get_db_session)],
    principal: Annotated[TenantPrincipal, require_permission_any_credential("run.status")],
) -> DetectionOnlyOutputsResponse:
    """Return the run's recorded hook and projected-rule outputs.

    The run is resolved through the shared org-scoped run loader (RFC team
    boundary included), so a missing or out-of-scope run answers 404 and never
    an empty list. Every item carries reported provenance naming its author
    and the canonical detection-only label. This surface is not prevention.
    """
    async with session.begin():
        await set_rls_org(session, principal.organisation_id)
        await set_rls_user_context(session, principal.account_id, principal.org_role)
        await apply_principal_credential_scope(session, principal)
        run = await load_run_in_scope(session, principal, run_id)
        if run is None:
            raise HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail=MSG_RUN_NOT_FOUND)
        rows = await list_detection_only_outputs(session, run_id=run_id)

    try:
        items = [
            DetectionOnlyOutputItem(
                id=row.id,
                run_id=row.run_id,
                source_kind=row.source_kind,
                source_name=row.source_name,
                output=row.output,
                summary=row.summary,
                author=row.author,
                provenance_class=row.provenance_class,
                detection_only=row.detection_only,
                label=row.label,
                recorded_at=row.recorded_at,
            )
            for row in rows
        ]
        assert_detection_only_evidence([item.model_dump(mode="json") for item in items])
    except (DetectionOnlyContractError, ValidationError) as exc:
        raise HTTPException(
            status_code=http_status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Detection-only output contract violated",
        ) from exc
    return DetectionOnlyOutputsResponse(run_id=run_id, outputs=items)


__all__ = [
    "DetectionOnlyOutputItem",
    "DetectionOnlyOutputsResponse",
    "list_detection_only_outputs_endpoint",
    "router",
]
