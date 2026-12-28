"""Read-only Workspace rules surface (RULES-01/02/03).

The Workspace rules surface serves the read-only compiled rule artefact and
its repository source, names the drift state between them and labels projected
files and hook outputs as reported detection-only data. The compiled artefact
is never editable in the product: only GET routes are registered here, so a
PUT/PATCH/DELETE edit attempt answers 405.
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
from farna.api.dependencies import get_db_session, require_permission_any_credential
from farna.api.run_scope import load_run_in_scope
from farna.auth.dependencies import apply_principal_credential_scope
from farna.auth.jwt import TenantPrincipal
from farna.binding_snapshot.historical import load_run_binding_snapshot_in_session
from farna.composition_root.workspace_rules import build_workspace_rules_view
from farna.db.crud.workspace_rules import load_workspace_rules
from farna.db.rls import set_rls_org, set_rls_user_context
from farna.detection_only import (
    DETECTION_ONLY_DISCLOSURE,
    DetectionOnlyContractError,
    assert_detection_only_evidence,
)
from farna.provenance_classes import ProvenanceClass

router = APIRouter(prefix="/api/v1", tags=["workspace-rules"])

WORKSPACE_RULES_READ_PERMISSION = "workspace_rules.read"
_MSG_DETECTION_ONLY_CONTRACT = "Detection-only output contract violated"
DetectionOnlyLabel = Literal["detection-only"]
_DETECTION_ONLY_LABEL: DetectionOnlyLabel = "detection-only"


class WorkspaceRuleSourceFile(BaseModel):
    """One repository rule-source file shown read-only beside the artefact."""

    path: str
    content: str


class WorkspaceRuleRepositorySource(BaseModel):
    """The repository source the compiled rule artefact was produced from."""

    url: str | None = None
    ref: str | None = None
    files: list[WorkspaceRuleSourceFile] = Field(default_factory=list)
    provenance_class: Literal[ProvenanceClass.REPORTED] = ProvenanceClass.REPORTED
    detection_only: Literal[True] = True
    label: DetectionOnlyLabel = _DETECTION_ONLY_LABEL


class WorkspaceRulesCompiledArtefact(BaseModel):
    """The immutable compiled rule artefact, always exposed read-only."""

    stack_tuple: str
    source_digest: str
    digest: str
    source_digests: list[dict[str, Any]] = Field(default_factory=list)
    documents: list[dict[str, Any]] = Field(default_factory=list)
    read_only: Literal[True] = True
    provenance_class: Literal[ProvenanceClass.REPORTED] = ProvenanceClass.REPORTED
    detection_only: Literal[True] = True
    label: DetectionOnlyLabel = _DETECTION_ONLY_LABEL


class WorkspaceRulesDriftState(BaseModel):
    """The named drift state between repository source and compiled artefact."""

    state: Literal["in_sync", "source_changed", "compiled_stale", "source_missing"]
    label: str
    source_digest: str | None = None
    compiled_digest: str | None = None
    detail: str


class WorkspaceRulesProjectedFile(BaseModel):
    """One projected rule file labelled reported detection-only data."""

    path: str
    content: str
    content_digest: str
    author: str
    provenance_class: Literal[ProvenanceClass.REPORTED] = ProvenanceClass.REPORTED
    detection_only: Literal[True] = True
    label: DetectionOnlyLabel = _DETECTION_ONLY_LABEL


class WorkspaceRulesProvenance(BaseModel):
    """Reported provenance naming the author and detection-only label."""

    provenance_class: Literal[ProvenanceClass.REPORTED] = ProvenanceClass.REPORTED
    author: str
    detection_only: Literal[True] = True
    label: DetectionOnlyLabel = _DETECTION_ONLY_LABEL


class WorkspaceRulesResponse(BaseModel):
    """The read-only Workspace rules state with drift, source and provenance."""

    stack_tuple: str
    repository_source: WorkspaceRuleRepositorySource | None = None
    compiled_artefact: WorkspaceRulesCompiledArtefact | None = None
    compiled_at: datetime | None = None
    drift: WorkspaceRulesDriftState
    projected_files: list[WorkspaceRulesProjectedFile] = Field(default_factory=list)
    detection_only_outputs: list[dict[str, Any]] = Field(default_factory=list)
    provenance: WorkspaceRulesProvenance
    provenance_class: Literal[ProvenanceClass.REPORTED] = ProvenanceClass.REPORTED
    detection_only: Literal[True] = True
    label: DetectionOnlyLabel = _DETECTION_ONLY_LABEL
    disclosure: str = Field(default=DETECTION_ONLY_DISCLOSURE)


class WorkspaceRulesRunSnapshotResponse(BaseModel):
    """The compiled rule artefact digest resolved from one run's frozen snapshot."""

    run_id: uuid.UUID
    slot: Literal["rules_projection"] = "rules_projection"
    compiled_artefact_digest: str | None = None
    snapshot_available: bool
    resolved_from: Literal["run_snapshot"] = "run_snapshot"
    digest_provenance: Literal["derived", "unavailable"] = "unavailable"
    provenance_class: Literal[ProvenanceClass.REPORTED] = ProvenanceClass.REPORTED
    detection_only: Literal[True] = True
    label: DetectionOnlyLabel = _DETECTION_ONLY_LABEL
    disclosure: str = Field(default=DETECTION_ONLY_DISCLOSURE)


def _workspace_rules_response(view: dict[str, Any]) -> WorkspaceRulesResponse:
    try:
        assert_detection_only_evidence(view.get("detection_only_outputs", []))
        return WorkspaceRulesResponse.model_validate(view)
    except (DetectionOnlyContractError, ValidationError) as exc:
        raise HTTPException(
            status_code=http_status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=_MSG_DETECTION_ONLY_CONTRACT,
        ) from exc


@router.get("/workspace-rules")
async def get_workspace_rules(
    session: Annotated[AsyncSession, Depends(get_db_session)],
    principal: Annotated[TenantPrincipal, require_permission_any_credential(WORKSPACE_RULES_READ_PERMISSION)],
) -> WorkspaceRulesResponse:
    """Return the read-only compiled rule artefact, source and named drift state."""
    async with session.begin():
        await set_rls_org(session, principal.organisation_id)
        await set_rls_user_context(session, principal.account_id, principal.org_role)
        await apply_principal_credential_scope(session, principal)
        row = await load_workspace_rules(session, organisation_id=principal.organisation_id)
        view = build_workspace_rules_view(
            repository_url=getattr(row, "repository_url", None),
            repository_ref=getattr(row, "repository_ref", None),
            source_files=getattr(row, "source_files", None),
            compiled_artefact=getattr(row, "compiled_artefact", None),
            compiled_artefact_digest=getattr(row, "compiled_artefact_digest", None),
            pinned_digest=getattr(row, "pinned_digest", None),
            compiled_at=getattr(row, "compiled_at", None),
        )
    return _workspace_rules_response(view)


@router.get("/runs/{run_id}/workspace-rules")
async def get_run_workspace_rules(
    run_id: uuid.UUID,
    session: Annotated[AsyncSession, Depends(get_db_session)],
    principal: Annotated[TenantPrincipal, require_permission_any_credential(WORKSPACE_RULES_READ_PERMISSION)],
) -> WorkspaceRulesRunSnapshotResponse:
    """Resolve a run's compiled rule digest from its frozen binding snapshot only."""
    async with session.begin():
        await set_rls_org(session, principal.organisation_id)
        await set_rls_user_context(session, principal.account_id, principal.org_role)
        await apply_principal_credential_scope(session, principal)
        run = await load_run_in_scope(session, principal, run_id)
        if run is None:
            raise HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail=MSG_RUN_NOT_FOUND)
        snapshots = await load_run_binding_snapshot_in_session(
            session,
            org_id=principal.organisation_id,
            run_id=run_id,
        )
    digest: str | None = None
    if snapshots is not None:
        for snapshot in snapshots:
            if snapshot.slot != "rules_projection":
                continue
            raw_digest = snapshot.binding_config.get("compiled_artefact_digest")
            if isinstance(raw_digest, str) and raw_digest.strip():
                digest = raw_digest
            break
    return WorkspaceRulesRunSnapshotResponse(
        run_id=run_id,
        compiled_artefact_digest=digest,
        snapshot_available=snapshots is not None,
        digest_provenance="derived" if digest is not None else "unavailable",
    )


__all__ = [
    "WORKSPACE_RULES_READ_PERMISSION",
    "WorkspaceRuleRepositorySource",
    "WorkspaceRuleSourceFile",
    "WorkspaceRulesCompiledArtefact",
    "WorkspaceRulesDriftState",
    "WorkspaceRulesProjectedFile",
    "WorkspaceRulesProvenance",
    "WorkspaceRulesResponse",
    "WorkspaceRulesRunSnapshotResponse",
    "get_run_workspace_rules",
    "get_workspace_rules",
    "router",
]
