"""Check management endpoints.

URLs:
    POST   /api/v1/checks              — create a check definition (operator or admin)
    GET    /api/v1/runs/{run_id}/checks — list check results for a run
    POST   /api/v1/checks/compare      — side-by-side comparison of two runs
    GET    /api/v1/checks/coverage     — check coverage map for a pipeline
    POST   /api/v1/checks/from-run     — create check definition from run data (operator or admin)
    PUT    /api/v1/checks/{check_id}    — update a check definition (operator or admin)
    PUT    /api/v1/checks/suites/{suite_id}/alerting — configure regression alerting (admin only)
    POST   /api/v1/check-datasets      — create a check dataset (admin only)
    GET    /api/v1/check-datasets      — list check datasets
    GET    /api/v1/check-datasets/{id} — get check dataset (team-scoped)
    PATCH  /api/v1/check-datasets/{id} — update check dataset (team-scoped, admin only)
    DELETE /api/v1/check-datasets/{id} — soft-delete check dataset (team-scoped, admin only)
    POST   /api/v1/check-suites        — create a check suite (admin only)
    GET    /api/v1/check-suites        — list check suites
    GET    /api/v1/check-suites/{id}   — get check suite (team-scoped)
    PATCH  /api/v1/check-suites/{id}   — update check suite (team-scoped, admin only)
    DELETE /api/v1/check-suites/{id}   — delete check suite (team-scoped, admin only)
    POST   /api/v1/checks/{check_id}/policy-gate       — create a policy gate (409 if one exists; PUT replaces)
    PUT    /api/v1/checks/{check_id}/policy-gate       — update a policy gate's action
    DELETE /api/v1/checks/{check_id}/policy-gate       — soft-delete a policy gate
    GET    /api/v1/checks/{check_id}/policy-gate       — read a policy gate
    PATCH  /api/v1/checks/{check_id}/policy-gate/toggle — enable/disable a policy gate
"""

import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError, ProgrammingError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from farna.api.constants import (
    MSG_DB_OPERATION_FAILED,
    MSG_FEATURE_NOT_AVAILABLE,
    MSG_PIPELINE_NOT_FOUND,
    MSG_RESOURCE_ALREADY_EXISTS,
    MSG_RUN_NOT_FOUND,
)
from farna.api.db_error_handling import handle_db_errors, raise_session_contract_error
from farna.api.dependencies import (
    deny_break_glass_mint,
    get_db_session,
    require_permission,
    require_team_membership_or_admin,
)
from farna.api.pagination_params import validate_page
from farna.api.run_scope import run_visible_to_principal
from farna.api.team_scope import (
    resolve_check_dataset_team_scope,
    resolve_check_suite_team_scope,
    validate_owner_team_for_create,
)
from farna.auth.dependencies import get_current_tenant_user
from farna.auth.jwt import TenantPrincipal
from farna.auth.permissions import PermissionDenied, assert_grant, assert_org_role, resolve_required
from farna.auth.team_rbac import org_role_level
from farna.core.audit_coverage import audited
from farna.core.audit_logger import append_audit_event
from farna.core.check_engine.author_warnings import check_author_warnings
from farna.core.check_engine.check_definition_write import (
    CheckWriteOptions,
    create_or_update_check,
    validate_guardrail_request,
)
from farna.core.check_engine.coverage_gap import (
    DEFAULT_DIVERGENCE_THRESHOLD,
    DEFAULT_MIN_RUNS,
    compute_coverage_gap,
)
from farna.core.check_engine.policy_gate import (
    PolicyGateBindingViolationError,
    is_policy_gate_weakening,
    validate_binding,
)
from farna.core.check_engine.suite_run import (
    CHECK_LEADERBOARD_DEFAULT_DAYS,
    CHECK_LEADERBOARD_MAX_DAYS,
    aggregate_check_leaderboard,
    bucket_check_timeseries,
    build_check_leaderboard_query,
    build_check_pipelines_query,
    build_check_timeseries_query,
    summarise_check_timeseries,
)
from farna.core.checks.finding_resolver import (
    FindingResolutionError,
    apply_mute_policy,
    load_trigger_event_finding,
)
from farna.core.checks.finding_resolver import (
    resolve_finding as resolve_finding_core,
)
from farna.core.node_output_split import node_return
from farna.db.crud._gate_advisory_lock import acquire_gate_advisory_lock, with_gate_advisory_lock
from farna.db.crud.check_run import non_guardrail_check_results_clause
from farna.db.crud.run_node_outputs import read_run_blobs
from farna.db.crud.workspace import require_workspace_id, require_workspace_open
from farna.db.models.check import Check
from farna.db.models.check_dataset import CheckDataset
from farna.db.models.check_result import CheckResult
from farna.db.models.check_suite import CheckSuite
from farna.db.models.pipeline import Pipeline
from farna.db.models.policy_gate import PolicyGate
from farna.db.models.run import Run
from farna.db.models.trigger_event_finding import TriggerEventFinding
from farna.db.rls import set_rls_org, set_rls_user_context
from farna.db.soft_delete import include_soft_deleted
from farna.db.sqlstates import sqlstate_of

_CODE_CHECKS_CREATE_CHECK_DEFINITION = "checks.create_check_definition"
_CODE_CHECK_LIST = "check.list"
_CODE_CHECKS_LIST_CHECK_DEFINITIONS = "checks.list_check_definitions"
_CODE_CHECKS_CHECK_COVERAGE = "checks.check_coverage"
_CODE_CHECKS_GET_CHECK_DEFINITION = "checks.get_check_definition"
_MSG_CHECK_DEFINITION_NOT_FOUND = "Check definition not found"
_CODE_CHECKS_UPDATE_CHECK_DEFINITION = "checks.update_check_definition"
_CODE_CHECKS_DELETE_CHECK_DEFINITION = "checks.delete_check_definition"
_CODE_CHECKS_LIST_RUN_CHECKS = "checks.list_run_checks"
_CODE_CHECKS_COMPARE_CHECKS = "checks.compare_checks"
_CODE_CHECKS_CREATE_CHECK_RUN = "checks.create_check_from_run"
_CODE_CHECKS_LEADERBOARD = "checks.leaderboard"
_CODE_CHECKS_TIMESERIES = "checks.timeseries"
_CODE_CHECKS_SUITE_ALERTING = "checks.suite_alerting"
_CODE_CHECKS_COVERAGE_GAP = "checks.coverage_gap"
_CODE_CHECKS_POLICY_GATE_CREATE = "checks.policy_gate.create"
_CODE_CHECKS_POLICY_GATE_UPDATE = "checks.policy_gate.update"
_CODE_CHECKS_POLICY_GATE_DELETE = "checks.policy_gate.delete"
_CODE_CHECKS_POLICY_GATE_GET = "checks.policy_gate.get"
_PERMISSION_GATE_CREATE = "gate.create"
_PERMISSION_GATE_EDIT = "gate.edit"
_PERMISSION_GATE_RAISE = "gate.enforcement.raise"
_PERMISSION_GATE_WEAKEN = "gate.enforcement.weaken"
_CHECK_TYPE_PATTERN = r"^(model_judge|regex|json_schema|custom_function|guardrail|human_set)$"
_POLICY_GATE_ACTION_PATTERN = r"^(warn|escalate|block)$"
# FAR-939 chunk 12 — gate evaluation-mode vocabulary (migration 0316 CHECK).
_POLICY_GATE_EVALUATION_MODE_PATTERN = r"^(automatic|human)$"
_MSG_CHECK_SUITE_NOT_FOUND = "Check suite not found"
_MSG_POLICY_GATE_NOT_FOUND = "Policy gate not found for this check"
_MSG_POLICY_GATE_CONFLICT = "A policy gate for this check was created concurrently. Please retry."
_MSG_POLICY_GATE_ALREADY_EXISTS = "A policy gate for this check already exists. Use PUT to update it."
_MSG_POLICY_GATE_LOCK_TIMEOUT = "Gate save is temporarily unavailable due to high contention. Please retry."
_CODE_CHECK_DEFINITION_UPDATE = "check.definition.update"
_CODE_CHECK_DEFINITION_DELETE = "check.definition.delete"
_CODE_CHECK_DEFINITION_CREATE = "check.definition.create"
_CODE_CHECKS_RESOLVE_FINDING = _CODE_CHECK_DEFINITION_UPDATE
_CODE_CHECKS_GET_ACCEPTANCE_RATE = "check.list"
_CODE_CHECKS_MUTE_POLICY = _CODE_CHECK_DEFINITION_UPDATE
_MSG_FINDING_NOT_FOUND = "Finding not found"
_VISIBILITY_PATTERN = "^(org|team)$"

_MSG_POLICY_GATE_CASCADE_CONFLICT = "Cannot delete this check: it has policy gate decision records. Remove the associated pipeline run(s) or wait for decision retention cleanup before deleting."
_RESOLUTION_PATTERN = r"^(accepted|dismissed|superseded|pending)$"
_log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1", tags=["checks"])


# ---------------------------------------------------------------------------
# Request / response schemas
# ---------------------------------------------------------------------------


class CreateCheckRequest(BaseModel):
    model_config = {"extra": "forbid"}

    pipeline_id: uuid.UUID
    node_id: uuid.UUID | None = None
    name: str = Field(min_length=1, max_length=255)
    check_type: str = Field(pattern=_CHECK_TYPE_PATTERN)
    config_json: dict[str, Any] = Field(default_factory=dict)
    pass_threshold: float | None = Field(None, ge=0.0, le=1.0)
    suite_id: str | None = None


class CheckDefinitionResponse(BaseModel):
    model_config = {"populate_by_name": True}
    id: uuid.UUID
    pipeline_id: uuid.UUID
    node_id: uuid.UUID | None
    name: str
    check_type: str
    config_json: dict[str, Any]
    pass_threshold: float | None = None
    suite_id: str | None = None
    # Check-definition version (FAR-382): additive/optional, defaults to 1 so
    # existing clients that don't read it keep working unchanged.
    version: int = 1
    pre_version_raw: dict[str, Any] | None = None
    created_by: uuid.UUID = Field(validation_alias="account_id")
    # ADR 066 §0: the judge's display string is composed in
    # ``typed_judge.naming`` (never in a view).
    judge: dict[str, Any] | None = None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _mask_guardrail_check_internals(
    config_json: Any,
    pre_version_raw: Any,
) -> tuple[dict[str, Any], Any]:
    """Mask a guardrail check row's deny-rule internals for sub-admin readers.

    ``pre_version_raw`` snapshots the previous ``config_json`` on an edit
    (``{"config_json": ...}``), so it carries the same deny-rule internals and
    must be masked too — masking only the live row would leave the prior
    pattern/schema readable.
    """
    from farna.core.guardrails.config import mask_engine_config

    masked_config = mask_engine_config(config_json or {})
    if isinstance(pre_version_raw, dict) and isinstance(pre_version_raw.get("config_json"), dict):
        pre_version_raw = {
            **pre_version_raw,
            "config_json": mask_engine_config(pre_version_raw["config_json"]),
        }
    return masked_config, pre_version_raw


def _check_def_to_dict(
    check_row: Check,
    *,
    mask_guardrail_internals: bool = False,
) -> dict[str, Any]:
    """Convert an ``Check`` row to the response dict.

    Returns the public fields only; ``failure_behaviour`` is excluded from the
    response shape (it is an internal column, not exposed to callers).

    ``mask_guardrail_internals`` replaces a guardrail row's deny-rule internals
    (regex ``pattern``, JSON ``schema``, ``redaction[].path``) with the
    config-as-code redaction mask, mirroring ``GET /guardrails/config``. The
    caller sets it for roles below admin — those internals are exactly what the
    elevated (admin-only) guardrail read exists to protect, so the widened
    ``check.list`` viewer read must not expose them.
    """
    config_json = check_row.config_json
    pre_version_raw = getattr(check_row, "pre_version_raw", None)
    if mask_guardrail_internals and check_row.check_type == "guardrail":
        config_json, pre_version_raw = _mask_guardrail_check_internals(config_json, pre_version_raw)
    out: dict[str, Any] = {
        "id": str(check_row.id),
        "pipeline_id": str(check_row.pipeline_id),
        "node_id": str(check_row.node_id) if check_row.node_id else None,
        "name": check_row.name,
        "check_type": check_row.check_type,
        "config_json": config_json,
        "pass_threshold": float(check_row.pass_threshold) if check_row.pass_threshold is not None else None,
        "suite_id": check_row.suite_id,
        "account_id": str(check_row.account_id),
        "version": getattr(check_row, "version", 1),
        "pre_version_raw": pre_version_raw,
    }
    if check_row.check_type == "model_judge":
        from farna.core.check_engine.typed_judge import (
            backing_display,
            is_typed_judge_config,
            legacy_judge_display,
        )

        config = check_row.config_json or {}
        if is_typed_judge_config(config):
            raw_backing = config.get("backing")
            backing: dict[str, Any] = raw_backing if isinstance(raw_backing, dict) else {}
            out["judge"] = {
                "display": backing_display(
                    kind=str(backing.get("kind") or "model_backend"),
                    vendor=backing.get("vendor"),
                    model=backing.get("model"),
                )
            }
        else:
            out["judge"] = {"display": legacy_judge_display()}
    return out


def _assert_gate_reason(reason: str | None) -> str:
    """Return a normalized audit reason, refusing blank weakening reasons."""
    normalized = (reason or "").strip()
    if not normalized:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="A non-blank reason is required when weakening a policy gate.",
        )
    return normalized


def _require_gate_action_permission(
    principal: TenantPrincipal,
    *,
    permission: str,
) -> None:
    """Enforce the gate-specific role/grant permission inside the handler."""
    try:
        assert_org_role(principal.org_role, resolve_required(permission), permission)
        assert_grant(principal.key_grants, permission)
    except (PermissionDenied, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Permission '{permission}' is required for this policy-gate action.",
        ) from exc


def _assert_check_definition_write_role(principal: TenantPrincipal, action: str) -> None:
    """Operator-or-admin may create/update check definitions (FAR-735).

    The ``require_permission`` dependency already enforces the ADR 047 registry
    floor (``check.definition.create`` / ``check.definition.update`` resolve to
    ``operator``), so callers reaching this guard with a JWT org role below
    ``operator`` are exactly the viewer/runner cases the registry could not
    stop at the dependency layer (e.g. a runner with a broader legacy bundle).
    Fail-closed on an unknown/missing role: below-floor callers receive 403.
    Delete is NOT covered here — it stays admin-only, mirroring the MCP tool.
    """
    if principal.org_role is None or org_role_level(principal.org_role) < org_role_level("operator"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Only operators or admins can {action} check definitions",
        )


def _validate_guardrail_request(
    *,
    check_type: str,
    config_json: dict[str, Any] | None,
) -> None:
    """Graph-save validation for guardrail definitions (FAR-208 item 5).

    Validates the config vocabulary and detection type, delegating to the
    consolidated validator in ``check_definition_write``.
    """
    validate_guardrail_request(
        check_type=check_type,
        config_json=config_json,
    )


class UpdateCheckRequest(BaseModel):
    model_config = {"extra": "forbid"}

    node_id: uuid.UUID | None = None
    name: str | None = Field(None, min_length=1, max_length=255)
    check_type: str | None = Field(None, pattern=_CHECK_TYPE_PATTERN)
    config_json: dict[str, Any] | None = None
    pass_threshold: float | None = Field(None, ge=0.0, le=1.0)
    suite_id: str | None = None


class CheckDefinitionListResponse(BaseModel):
    items: list[CheckDefinitionResponse]
    total: int
    page: int
    page_size: int


class CheckSuiteAlertingRequest(BaseModel):
    """Per-suite regression alerting configuration (FAR-379)."""

    # Rolling N-run baseline window used when resolving the comparison baseline:
    # ``N`` forms the baseline from the N most-recent completed same-tuple prior
    # runs; NULL keeps the single-latest baseline. The window controls HOW MANY
    # prior runs form the baseline, never WHETHER to compare or alert — a NULL
    # window does NOT disable alerting.
    baseline_window: int | None = Field(None, ge=1)
    # Pass-rate drop threshold (fraction 0..1) the observed drop must exceed.
    # NULL defers entirely to the Phase 3 ``regressed`` detection flag.
    minimum_delta: float | None = Field(None, ge=0.0, le=1.0)
    # Silence window (minutes) between regression alerts for a suite. NULL = no
    # time-based rate limit (idempotency on suite_run_id still applies).
    cooldown: int | None = Field(None, ge=0)


class CheckSuiteAlertingResponse(BaseModel):
    suite_id: uuid.UUID
    baseline_window: int | None
    minimum_delta: float | None
    cooldown: int | None


# ---------------------------------------------------------------------------
# Policy Gate request / response schemas (FAR-1106, chunk 6)
# ---------------------------------------------------------------------------


class PolicyGateCreateRequest(BaseModel):
    """Request body for POST /api/v1/checks/{check_id}/policy-gate."""

    model_config = {"extra": "forbid"}

    action: str = Field(pattern=_POLICY_GATE_ACTION_PATTERN)
    reason: str | None = Field(None, max_length=2000)
    # FAR-939 chunk 12: 'automatic' (default — current behaviour) or 'human'
    # (the HITL decision is the gate's evaluation result). OPTIONAL on the
    # wire (omitted → 'automatic'), so a caller that does not know about the
    # field keeps today's behaviour and the generated OpenAPI types leave
    # the field optional for existing clients.
    #
    # FAR-1750: POST is CREATE-ONLY. An omitted mode defaults to 'automatic'
    # on a fresh create; it never means "inherit from an existing gate",
    # because a POST onto a check that already has a live gate is refused
    # with 409. Replacing a gate — including changing its mode — is PUT.
    evaluation_mode: str | None = Field(None, pattern=_POLICY_GATE_EVALUATION_MODE_PATTERN)


class PolicyGateUpdateRequest(BaseModel):
    """Request body for PUT /api/v1/checks/{check_id}/policy-gate."""

    model_config = {"extra": "forbid"}

    action: str = Field(pattern=_POLICY_GATE_ACTION_PATTERN)
    reason: str | None = Field(None, max_length=2000)
    # FAR-939 chunk 12 — PUT is a full replace of the mutable config (like
    # ``action``), so this field joins the mutable set and the
    # ``pre_version_raw`` snapshot key set. Optional on the wire: omitted
    # PRESERVES the live gate's mode (a caller that sends only ``action``
    # never resets a ``human`` gate); an explicit value — including
    # ``'automatic'`` — writes it.
    evaluation_mode: str | None = Field(None, pattern=_POLICY_GATE_EVALUATION_MODE_PATTERN)


class PolicyGateToggleRequest(BaseModel):
    """Request body for PATCH /api/v1/checks/{check_id}/policy-gate/toggle.

    Toggles the operator safety control (CO-5).  Setting ``enabled``
    atomically stamps the corresponding timestamp so the symmetric CHECK
    constraint (ck_policy_gates_enabled_timestamps) is always satisfied.
    """

    model_config = {"extra": "forbid"}

    enabled: bool


class PolicyGateResponse(BaseModel):
    """Response body for GET /api/v1/checks/{check_id}/policy-gate."""

    id: uuid.UUID
    check_id: uuid.UUID
    action: str
    # FAR-939 chunk 12: surfaced on every gate read so a write is verifiable
    # through the same surface (contract round-trip).
    evaluation_mode: str = "automatic"
    version: int
    pre_version_raw: dict[str, Any] | None = None
    warnings: list[dict[str, str]] = Field(default_factory=list)
    # FAR-967 operator safety control (CO-5): surfaced on every gate read.
    enabled: bool
    enabled_at: datetime | None = None
    disabled_at: datetime | None = None


# ---------------------------------------------------------------------------
# Policy Gate helpers — shared advisory lock and create-only POST
# ---------------------------------------------------------------------------

# The per-check advisory lock is SHARED with the declarative graph writer
# (``farna.db.crud.pipeline``): both serialise through
# ``farna.db.crud._gate_advisory_lock`` — the SAME ``policy_gate:<check_id>``
# key through ``hashtext`` (FAR-1688). The helper lives in a neutral
# ``db``-side module because the ``db-does-not-import-core`` import-linter
# contract forbids ``farna.db`` -> ``farna.api``, so this layer cannot own
# the helper the DB layer also needs.


async def _create_gate(
    check_id: uuid.UUID,
    gate_fields: dict[str, Any],
    session: AsyncSession,
    principal: "TenantPrincipal",
) -> PolicyGate:
    """Create a PolicyGate under the per-check advisory lock (POST is create-only).

    FAR-1750 (decision of record): POST creates, PUT replaces. Re-checking for
    a live gate inside the advisory lock (which serialises concurrent creates)
    means a check that already has a live gate is REFUSED with a typed 409 —
    the caller must PUT. Making POST create-only removes the silent
    ``human → automatic`` downgrade class structurally: there is no replace
    path here that could reset the gate's ``evaluation_mode`` or its
    operator-controlled ``enabled`` state.

    A fresh create stamps ``version=1``, ``enabled=True``, ``enabled_at=now``,
    ``disabled_at=NULL`` (the CHECK-acceptable creation state, CO-2) and the
    supplied ``evaluation_mode`` (or ``"automatic"`` when absent).

    A second ``UniqueViolation`` while holding the lock (the live-gate check
    saw nothing and a concurrent writer committed in between) is a true race
    that could not be resolved → 409 Conflict.
    """

    async def _do_insert() -> PolicyGate:
        # Re-check for a live gate (the advisory lock serialises concurrent requests)
        existing = await session.execute(
            select(PolicyGate).where(
                PolicyGate.check_id == check_id,
                PolicyGate.deleted_at.is_(None),
            )
        )
        if existing.scalar_one_or_none() is not None:
            # FAR-1750: create-only. Replacing is PUT's job; a POST must
            # never mutate (or soft-delete) the live gate.
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=_MSG_POLICY_GATE_ALREADY_EXISTS,
            )
        now = datetime.now(UTC)
        new_gate = PolicyGate(
            organisation_id=principal.organisation_id,
            check_id=check_id,
            node_id=gate_fields["node_id"],
            action=gate_fields["action"],
            # FAR-939 chunk 12: carried exactly as ``action`` is. FAR-1750:
            # a fresh create falls back to ``"automatic"`` when the caller
            # omitted the mode; there is no inherit-on-replace path.
            evaluation_mode=gate_fields.get("evaluation_mode") or "automatic",
            version=1,
            enabled=True,
            enabled_at=now,
            disabled_at=None,
        )
        session.add(new_gate)
        await session.flush()
        return new_gate

    return await with_gate_advisory_lock(check_id, session, _do_insert)


async def _load_check_or_404(
    session: AsyncSession,
    check_id: uuid.UUID,
    principal: TenantPrincipal,
) -> Check:
    """Load a check scoped to the principal's org, or raise 404.

    Shared by every policy-gate handler so the org-scoped lookup and its
    404 mapping are defined once (also keeps SonarCloud's copy-paste gate
    quiet: four identical inline blocks previously counted as new-code
    duplication).
    """
    result = await session.execute(
        select(Check).where(
            Check.id == check_id,
            Check.organisation_id == principal.organisation_id,
        )
    )
    check_row = result.scalar_one_or_none()
    if check_row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=_MSG_CHECK_DEFINITION_NOT_FOUND,
        )
    return check_row


async def _load_live_gate_or_404(
    session: AsyncSession,
    check_id: uuid.UUID,
    principal: TenantPrincipal,
) -> PolicyGate:
    """Load the live policy gate for a check, or raise 404.

    Shared by the update / delete / read handlers (see ``_load_check_or_404``
    for the duplication rationale).
    """
    result = await session.execute(
        select(PolicyGate).where(
            PolicyGate.check_id == check_id,
            PolicyGate.organisation_id == principal.organisation_id,
            PolicyGate.deleted_at.is_(None),
        )
    )
    gate = result.scalar_one_or_none()
    if gate is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=_MSG_POLICY_GATE_NOT_FOUND,
        )
    return gate


async def _collect_author_warnings(
    session: AsyncSession,
    principal: TenantPrincipal,
    check_row: Check,
    check_id: uuid.UUID,
) -> list[dict[str, str]]:
    """Run the FAR-957 §3.2 author-warning checks for a check's evidence keys.

    Advisory only — the checks never block binding. Only ``evidence_key`` is
    recognised (top-level or under ``detection``); a bare ``key`` is too
    ambiguous and would suppress genuine no_producer warnings. A check failure
    is logged and swallowed so telemetry/advisory trouble can never break the
    gate write.
    """
    ev_config = check_row.config_json or {}
    evidence_key_candidates: set[str] = set()
    if "evidence_key" in ev_config:
        evidence_key_candidates.add(str(ev_config["evidence_key"]))
    detection = ev_config.get("detection")
    if isinstance(detection, dict) and "evidence_key" in detection:
        evidence_key_candidates.add(str(detection["evidence_key"]))

    author_warnings: list[dict[str, str]] = []
    for ek in evidence_key_candidates:
        try:
            warnings_list = await check_author_warnings(
                session,
                org_id=principal.organisation_id,
                pipeline_id=check_row.pipeline_id,
                evidence_key=ek,
                binding_node_id=check_row.node_id,
            )
            author_warnings.extend(w.to_dict() for w in warnings_list)
        except Exception:
            _log.warning(
                "policy_gate.author_warnings_check_failed",
                extra={
                    "org_id": str(principal.organisation_id),
                    "check_id": str(check_id),
                    "evidence_key": ek,
                },
                exc_info=True,
            )
    return author_warnings


# ---------------------------------------------------------------------------
# Policy Gate endpoints (FAR-1106, chunk 6)
# ---------------------------------------------------------------------------


@router.post(
    "/checks/{check_id}/policy-gate",
    status_code=status.HTTP_201_CREATED,
    dependencies=[
        Depends(audited("policy_gate_created", "policy_gate", principal_dep=get_current_tenant_user)),
        Depends(deny_break_glass_mint),
    ],
    responses={
        400: {"description": "Bad Request — binding validation failed"},
        404: {"description": "Check not found"},
        409: {"description": "Conflict — a live gate already exists (use PUT), or concurrent creation"},
        503: {"description": "Service Unavailable — lock timeout"},
    },
)
@handle_db_errors(_CODE_CHECKS_POLICY_GATE_CREATE)
async def create_policy_gate(
    check_id: uuid.UUID,
    req: PolicyGateCreateRequest,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_CHECK_DEFINITION_UPDATE),
) -> PolicyGateResponse:
    """Create a PolicyGate for a check (operator or admin).

    POST is CREATE-ONLY (FAR-1750, decision of record): a check that already
    has a live gate is refused with a typed 409 — updating (including
    changing ``evaluation_mode``) is ``PUT``, which is the single replace
    path. With ``evaluation_mode`` omitted, a fresh create defaults to
    ``automatic``.

    Requires ``gate.create``; creating a ``block`` or ``escalate`` gate
    additionally requires ``gate.enforcement.raise`` (both enforced inside the
    handler, above the route's check-definition update floor). Creating a
    ``warn`` gate needs only ``gate.create``.

    ``validate_binding`` is called to verify the gate-to-check binding is
    valid (cross-tenancy, guardrail-typed, suite-scoped, node_id mismatch).
    Violations are logged at WARNING with structured context but the caller
    receives a generic 400 -- never the violation list or org identifiers
    (criteria 5-9).

    Concurrent creates are serialised via a transaction-scoped advisory lock
    (section 4.4/5).  A POST that finds a live gate while holding the lock →
    409; a ``UniqueViolation`` (true race) → 409. A lock-acquisition timeout
    (SQLSTATE 57014) → 503.
    """
    _require_gate_action_permission(principal, permission=_PERMISSION_GATE_CREATE)
    if req.action in {"block", "escalate"}:
        _require_gate_action_permission(principal, permission=_PERMISSION_GATE_RAISE)

    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            await set_rls_user_context(session, principal.account_id, principal.org_role)

            # Load the check to verify it exists and belongs to this org
            check_row = await _load_check_or_404(session, check_id, principal)

            # Validate binding (cross-tenancy, guardrail, suite-scoped, node_id mismatch)
            pg_fields = {
                "id": uuid.uuid4(),  # placeholder — real id assigned on insert
                "organisation_id": principal.organisation_id,
                "node_id": check_row.node_id,
            }
            ev_fields = {
                "id": check_row.id,
                "organisation_id": check_row.organisation_id,
                "node_id": check_row.node_id,
                "check_type": check_row.check_type,
            }
            try:
                validate_binding(pg_fields, ev_fields)
            except PolicyGateBindingViolationError as exc:
                _log.warning(
                    "Policy gate binding violation",
                    extra={"violations": exc.violations},
                )
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Policy gate binding is invalid. Check the check configuration.",
                ) from exc

            # Author-warning checks (FAR-957 §3.2): advisory only, never
            # blocks binding.
            author_warnings = await _collect_author_warnings(session, principal, check_row, check_id)

            gate_fields = {
                "action": req.action,
                # FAR-1750: POST is create-only, so an omitted mode simply
                # means "fresh create with the default"; there is no
                # inherit-on-replace semantics to preserve.
                "evaluation_mode": req.evaluation_mode or "automatic",
                "node_id": check_row.node_id,
            }

            try:
                gate = await _create_gate(check_id, gate_fields, session, principal)
            except IntegrityError:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=_MSG_POLICY_GATE_CONFLICT,
                ) from None

            # Audit log (best-effort — a failed audit never blocks the create)
            try:
                await append_audit_event(
                    session,
                    org_id=principal.organisation_id,
                    event_type="policy_gate.created",
                    actor_user_id=principal.account_id,
                    resource_type="policy_gate",
                    resource_id=gate.id,
                    payload_json={
                        "check_id": str(check_id),
                        "action": gate.action,
                        "evaluation_mode": gate.evaluation_mode,
                        "version": gate.version,
                        # FAR-967 F6: enforcement state is part of what the
                        # event records — an auditor must see whether the
                        # gate this event created is active.
                        "enabled": gate.enabled,
                        "reason": req.reason,
                    },
                )
            except Exception:
                _log.exception(
                    "policy_gate.create_audit_failed",
                    extra={
                        "org_id": str(principal.organisation_id),
                        "check_id": str(check_id),
                    },
                )
    except HTTPException:
        raise
    except ProgrammingError:
        _log.exception(_CODE_CHECKS_POLICY_GATE_CREATE)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_FEATURE_NOT_AVAILABLE,
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, "checks.create_policy_gate")
        # Detect lock-acquisition timeout (SQLSTATE 57014)
        if sqlstate_of(exc) == "57014":
            _log.warning(
                "policy_gate.create_lock_timeout",
                extra={"org_id": str(principal.organisation_id), "check_id": str(check_id)},
            )
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=_MSG_POLICY_GATE_LOCK_TIMEOUT,
            ) from None
        _log.exception(_CODE_CHECKS_POLICY_GATE_CREATE)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=MSG_DB_OPERATION_FAILED,
        ) from None
    except Exception:
        _log.exception(
            "policy_gate.create_error",
            extra={"org_id": str(principal.organisation_id), "check_id": str(check_id)},
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="An unexpected error occurred while creating the policy gate.",
        ) from None

    return PolicyGateResponse(
        id=gate.id,
        check_id=gate.check_id,
        action=gate.action,
        evaluation_mode=gate.evaluation_mode,
        version=gate.version,
        pre_version_raw=gate.pre_version_raw,
        warnings=author_warnings,
        enabled=gate.enabled,
        enabled_at=gate.enabled_at,
        disabled_at=gate.disabled_at,
    )


def _validate_gate_binding_or_400(gate: Any, check_row: Any, principal: TenantPrincipal) -> None:
    """Refuse a binding the gate-to-check linkage no longer satisfies (400)."""
    pg_fields = {
        "id": gate.id,
        "organisation_id": principal.organisation_id,
        "node_id": gate.node_id,
    }
    ev_fields = {
        "id": check_row.id,
        "organisation_id": check_row.organisation_id,
        "node_id": check_row.node_id,
        "check_type": check_row.check_type,
    }
    try:
        validate_binding(pg_fields, ev_fields)
    except PolicyGateBindingViolationError as exc:
        _log.warning(
            "Policy gate binding violation",
            extra={"violations": exc.violations},
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Policy gate binding is invalid. Check the check configuration.",
        ) from exc


def _resolve_gate_update_reason(
    previous_action: str,
    req: PolicyGateUpdateRequest,
    principal: TenantPrincipal,
) -> str | None:
    """Enforce the weaken/raise permission and resolve the stored reason.

    Enforcement order is warn < escalate < block FAR-1694 S5: a move to a
    higher rank needs ``gate.enforcement.raise``; a move to a lower rank needs
    ``gate.enforcement.weaken`` AND a non-blank audit reason.
    """
    if previous_action != req.action:
        if is_policy_gate_weakening(previous_action, req.action):
            _require_gate_action_permission(principal, permission=_PERMISSION_GATE_WEAKEN)
            return _assert_gate_reason(req.reason)
        _require_gate_action_permission(principal, permission=_PERMISSION_GATE_RAISE)
    return (req.reason or "").strip() or None


def _apply_policy_gate_update(
    gate: Any,
    req: PolicyGateUpdateRequest,
    principal: TenantPrincipal,
) -> tuple[str, str | None, dict[str, Any]]:
    """Mutate the live gate for the PUT. Returns ``(previous_action, reason, snapshot)``.

    ``pre_version_raw`` captures the key set of mutable fields (criteria
    17/18); the snapshot key set is derived from that same set, never a
    hardcoded list.
    """
    mutable_fields = {"action", "evaluation_mode", "reason"}
    snapshot = {field: getattr(gate, field) for field in mutable_fields}
    previous_action = gate.action
    reason = _resolve_gate_update_reason(previous_action, req, principal)
    gate.pre_version_raw = snapshot
    gate.version = (gate.version or 1) + 1
    gate.action = req.action
    gate.reason = reason
    # §3.1 preserve-on-omit: an omitted field PRESERVES the live mode (the
    # frontend gate write tracks only ``action``, so it must never reset a
    # ``human`` gate); an explicit value — including ``"automatic"`` — writes it.
    gate.evaluation_mode = req.evaluation_mode or gate.evaluation_mode or "automatic"
    return previous_action, reason, snapshot


async def _append_policy_gate_update_audit(
    session: AsyncSession,
    principal: TenantPrincipal,
    check_id: uuid.UUID,
    gate: Any,
    snapshot: dict[str, Any],
    previous_action: str,
    reason: str | None,
) -> None:
    """Best-effort audit event for a policy-gate update."""
    try:
        await append_audit_event(
            session,
            org_id=principal.organisation_id,
            event_type="policy_gate.updated",
            actor_user_id=principal.account_id,
            resource_type="policy_gate",
            resource_id=gate.id,
            payload_json={
                "check_id": str(check_id),
                "action": gate.action,
                "evaluation_mode": gate.evaluation_mode,
                "version": gate.version,
                "pre_version_raw": snapshot,
                "previous_action": previous_action,
                "new_action": gate.action,
                "reason": reason,
                # FAR-967 F6: record whether the gate this event updated is
                # actively enforcing (see create event).
                "enabled": gate.enabled,
            },
        )
    except Exception:
        _log.exception(
            "policy_gate.update_audit_failed",
            extra={
                "org_id": str(principal.organisation_id),
                "check_id": str(check_id),
            },
        )


@router.put(
    "/checks/{check_id}/policy-gate",
    dependencies=[
        Depends(audited("policy_gate_updated", "policy_gate", principal_dep=get_current_tenant_user)),
        Depends(deny_break_glass_mint),
    ],
    responses={
        400: {"description": "Bad Request — binding validation failed"},
        404: {"description": "Policy gate not found"},
        409: {"description": "Conflict — concurrent gate update"},
        503: {"description": "Service Unavailable — lock timeout"},
    },
)
@handle_db_errors(_CODE_CHECKS_POLICY_GATE_UPDATE)
async def update_policy_gate(
    check_id: uuid.UUID,
    req: PolicyGateUpdateRequest,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_CHECK_DEFINITION_UPDATE),
) -> PolicyGateResponse:
    """Update a PolicyGate's action (operator or admin).

    Requires ``gate.edit``; a transition that raises enforcement order
    (``warn < escalate < block``) additionally requires
    ``gate.enforcement.raise``, while a weakening transition requires the
    admin-only ``gate.enforcement.weaken`` plus a non-blank reason.

    Version increments on each edit (1→2→3).  ``pre_version_raw`` captures
    ALL currently-mutable fields as ``{"action": <value>,
    "evaluation_mode": <value>}`` — the snapshot key set equals the set of
    mutable fields (criteria 17/18). PUT is a full replace of the mutable
    config: a caller that sends only ``action`` PRESERVES the live
    gate's ``evaluation_mode`` (an omitted field never resets a
    ``human`` gate), while an explicit ``evaluation_mode`` — including
    ``'automatic'`` — writes it.

    ``validate_binding`` is called to verify the gate-to-check binding is
    still valid after the update.  Violations are logged at WARNING with
    structured context but the caller receives a generic 400 (criteria 5-9).

    The load-and-mutate runs under the same transaction-scoped advisory lock
    as create/toggle (FAR-1750), so a concurrent POST/PATCH cannot interleave
    with this read-modify-write. A lock-acquisition timeout (SQLSTATE 57014)
    surfaces through the standard 503 DB-error mapping.
    """
    _require_gate_action_permission(principal, permission=_PERMISSION_GATE_EDIT)

    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            await set_rls_user_context(session, principal.account_id, principal.org_role)
            # FAR-1750: serialise the whole load-and-mutate against a
            # concurrent POST/PATCH on the same check (the lock releases on
            # commit/rollback).
            await acquire_gate_advisory_lock(check_id, session)

            # Load the check and the existing live gate (404 when either is missing)
            check_row = await _load_check_or_404(session, check_id, principal)
            gate = await _load_live_gate_or_404(session, check_id, principal)

            # Validate binding (cross-tenancy, guardrail, suite-scoped, node_id mismatch)
            _validate_gate_binding_or_400(gate, check_row, principal)

            # Author-warning checks (FAR-957 §3.2): advisory only, never
            # blocks binding.  Wired into the update path (F4) because a
            # re-bind to a newly-racy key must surface the same advisory
            # warnings as a fresh create.
            author_warnings = await _collect_author_warnings(session, principal, check_row, check_id)

            # Snapshot pre_version_raw and apply the PUT's full-replace mutations.
            previous_action, reason, snapshot = _apply_policy_gate_update(gate, req, principal)

            # Audit log (best-effort)
            await _append_policy_gate_update_audit(session, principal, check_id, gate, snapshot, previous_action, reason)
    except HTTPException:
        raise
    except ProgrammingError:
        _log.exception(_CODE_CHECKS_POLICY_GATE_UPDATE)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_FEATURE_NOT_AVAILABLE,
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, "checks.update_policy_gate")
        _log.exception(_CODE_CHECKS_POLICY_GATE_UPDATE)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=MSG_DB_OPERATION_FAILED,
        ) from None
    except Exception:
        _log.exception(
            "policy_gate.update_error",
            extra={"org_id": str(principal.organisation_id), "check_id": str(check_id)},
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="An unexpected error occurred while updating the policy gate.",
        ) from None

    return PolicyGateResponse(
        id=gate.id,
        check_id=gate.check_id,
        action=gate.action,
        evaluation_mode=gate.evaluation_mode,
        version=gate.version,
        pre_version_raw=gate.pre_version_raw,
        warnings=author_warnings,
        enabled=gate.enabled,
        enabled_at=gate.enabled_at,
        disabled_at=gate.disabled_at,
    )


@router.delete(
    "/checks/{check_id}/policy-gate",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[
        Depends(
            audited("policy_gate_deleted", "policy_gate", principal_dep=get_current_tenant_user, fail_closed=True),
            scope="function",  # NOSONAR python:S930 - valid FastAPI Depends() kwarg; bundled signature is stale
        ),
        Depends(deny_break_glass_mint),
    ],
    responses={
        404: {"description": "Policy gate not found"},
        409: {"description": "Conflict — gate has decision records"},
    },
)
@handle_db_errors(_CODE_CHECKS_POLICY_GATE_DELETE)
async def delete_policy_gate(
    check_id: uuid.UUID,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_CHECK_DEFINITION_DELETE),
) -> None:
    """Soft-delete a PolicyGate (admin only).

    The gate inherits the check's edit permission — no separate permission
    check is performed (criterion 14).

    Sets ``deleted_at`` / ``deleted_by`` on the gate row.  The row remains
    (soft-deleted) but is no longer live.

    If the gate has existing ``PolicyGateDecision`` rows, the FK RESTRICT
    raises ``IntegrityError`` → mapped to a typed 409 naming the
    remediation (criterion 4a / §4.3a).
    """
    if principal.org_role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only admins can delete policy gates",
        )

    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            await set_rls_user_context(session, principal.account_id, principal.org_role)

            # Load the check and the existing live gate (404 when either is missing)
            await _load_check_or_404(session, check_id, principal)
            gate = await _load_live_gate_or_404(session, check_id, principal)

            gate_id = gate.id
            gate_action = gate.action

            # Soft-delete the gate
            gate.deleted_at = func.now()
            gate.deleted_by = principal.account_id

            # Audit log (best-effort)
            try:
                await append_audit_event(
                    session,
                    org_id=principal.organisation_id,
                    event_type="policy_gate.deleted",
                    actor_user_id=principal.account_id,
                    resource_type="policy_gate",
                    resource_id=gate_id,
                    payload_json={
                        "check_id": str(check_id),
                        "action": gate_action,
                    },
                )
            except Exception:
                _log.exception(
                    "policy_gate.delete_audit_failed",
                    extra={
                        "org_id": str(principal.organisation_id),
                        "check_id": str(check_id),
                    },
                )
    except HTTPException:
        raise
    except IntegrityError:
        # FK RESTRICT on PolicyGateDecision rows — gate has decision records
        _log.exception(_CODE_CHECKS_POLICY_GATE_DELETE)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=_MSG_POLICY_GATE_CASCADE_CONFLICT,
        ) from None
    except ProgrammingError:
        _log.exception(_CODE_CHECKS_POLICY_GATE_DELETE)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_FEATURE_NOT_AVAILABLE,
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, "checks.delete_policy_gate")
        _log.exception(_CODE_CHECKS_POLICY_GATE_DELETE)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=MSG_DB_OPERATION_FAILED,
        ) from None
    except Exception:
        _log.exception(
            "policy_gate.delete_error",
            extra={"org_id": str(principal.organisation_id), "check_id": str(check_id)},
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="An unexpected error occurred while deleting the policy gate.",
        ) from None


# ---------------------------------------------------------------------------
# Policy Gate toggle endpoint (FAR-967, CO-5 / CO-3)
# ---------------------------------------------------------------------------

_CODE_CHECKS_POLICY_GATE_TOGGLE = "checks.policy_gate.toggle"
_MSG_POLICY_GATE_TOGGLE_CHECK_VIOLATION = "Toggle would violate the enabled/disabled timestamp constraint. This is a server-side bug — please report it."


@router.patch(
    "/checks/{check_id}/policy-gate/toggle",
    # FAR-967 F2: a break-glass principal must not be able to flip
    # enforcement — the toggle carries the same mint deny as create /
    # update / delete.
    dependencies=[
        Depends(
            audited("policy_gate_toggled", "policy_gate", principal_dep=get_current_tenant_user, fail_closed=True),
            scope="function",  # NOSONAR python:S930 - valid FastAPI Depends() kwarg; bundled signature is stale
        ),
        Depends(deny_break_glass_mint),
    ],
    responses={
        404: {"description": "Policy gate not found"},
        503: {"description": "Service Unavailable — lock timeout"},
        500: {"description": "Internal Server Error"},
    },
)
@handle_db_errors(_CODE_CHECKS_POLICY_GATE_TOGGLE)
async def toggle_policy_gate(
    check_id: uuid.UUID,
    req: PolicyGateToggleRequest,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_CHECK_DEFINITION_UPDATE),
) -> PolicyGateResponse:
    """Enable or disable a PolicyGate (admin only).

    Toggles the ``enabled`` boolean and atomically stamps the corresponding
    timestamp so the symmetric CHECK constraint is always satisfied:

    - ``enabled=true``  → ``enabled_at=now(), disabled_at=NULL``
    - ``enabled=false`` → ``disabled_at=now(), enabled_at=NULL``

    The gate inherits the check's edit permission (OQ-3).  ``enabled`` is
    product state toggled via API/UI only — NEVER declarative / config-as-code
    (CO-3).

    The load-and-mutate runs under the same transaction-scoped advisory lock
    as create/update (FAR-967 F6) so a concurrent write cannot interleave
    with this read-modify-write.  A lock-acquisition timeout
    (SQLSTATE 57014) → 503.

    An audit-log entry is emitted (best-effort, same path as create/update).
    """
    if principal.org_role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only admins can toggle policy gates",
        )

    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            await set_rls_user_context(session, principal.account_id, principal.org_role)

            # Load check (404 when missing); the gate load happens under the
            # advisory lock below so it serialises against a concurrent
            # create or update (FAR-1750).
            await _load_check_or_404(session, check_id, principal)

            now = datetime.now(UTC)

            async def _do_toggle() -> tuple[PolicyGate, bool]:
                gate = await _load_live_gate_or_404(session, check_id, principal)
                pre_enabled = gate.enabled

                # Atomic toggle with timestamp stamping.
                # The CHECK constraint will reject invalid states at the DB layer;
                # we set the fields correctly so that never fires.
                if req.enabled:
                    gate.enabled = True
                    gate.enabled_at = now
                    gate.disabled_at = None
                else:
                    gate.enabled = False
                    gate.disabled_at = now
                    gate.enabled_at = None
                return gate, pre_enabled

            gate, pre_enabled = await with_gate_advisory_lock(check_id, session, _do_toggle)

            # Audit log (best-effort — a failed audit never blocks the toggle)
            try:
                await append_audit_event(
                    session,
                    org_id=principal.organisation_id,
                    event_type="policy_gate.toggled",
                    actor_user_id=principal.account_id,
                    resource_type="policy_gate",
                    resource_id=gate.id,
                    payload_json={
                        "check_id": str(check_id),
                        "enabled": req.enabled,
                        "pre_enabled": pre_enabled,
                        "action": gate.action,
                    },
                )
            except Exception:
                _log.exception(
                    "policy_gate.toggle_audit_failed",
                    extra={
                        "org_id": str(principal.organisation_id),
                        "check_id": str(check_id),
                    },
                )
    except HTTPException:
        raise
    except ProgrammingError:
        _log.exception(_CODE_CHECKS_POLICY_GATE_TOGGLE)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_FEATURE_NOT_AVAILABLE,
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, "checks.toggle_policy_gate")
        # Lock-acquisition timeout (SQLSTATE 57014) — same mapping as create.
        if sqlstate_of(exc) == "57014":
            _log.warning(
                "policy_gate.toggle_lock_timeout",
                extra={"org_id": str(principal.organisation_id), "check_id": str(check_id)},
            )
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=_MSG_POLICY_GATE_LOCK_TIMEOUT,
            ) from None
        # Detect CHECK-constraint violation (symmetric timestamp invariant)
        if sqlstate_of(exc) == "23514":
            _log.warning(
                "policy_gate.toggle_check_violation",
                extra={
                    "org_id": str(principal.organisation_id),
                    "check_id": str(check_id),
                    "enabled": req.enabled,
                },
            )
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=_MSG_POLICY_GATE_TOGGLE_CHECK_VIOLATION,
            ) from None
        _log.exception(_CODE_CHECKS_POLICY_GATE_TOGGLE)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=MSG_DB_OPERATION_FAILED,
        ) from None
    except Exception:
        _log.exception(
            "policy_gate.toggle_error",
            extra={
                "org_id": str(principal.organisation_id),
                "check_id": str(check_id),
            },
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="An unexpected error occurred while toggling the policy gate.",
        ) from None

    return PolicyGateResponse(
        id=gate.id,
        check_id=gate.check_id,
        action=gate.action,
        evaluation_mode=gate.evaluation_mode,
        version=gate.version,
        pre_version_raw=gate.pre_version_raw,
        enabled=gate.enabled,
        enabled_at=gate.enabled_at,
        disabled_at=gate.disabled_at,
    )


@router.get(
    "/checks/{check_id}/policy-gate",
    responses={
        404: {"description": "Policy gate not found"},
    },
)
@handle_db_errors(_CODE_CHECKS_POLICY_GATE_GET)
async def get_policy_gate(
    check_id: uuid.UUID,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_CHECK_LIST),
) -> PolicyGateResponse:
    """Read a PolicyGate for a check.

    Returns the gate's action and version.  Returns 404 when no gate exists
    (criterion 13).  The gate inherits the check's edit permission — no
    separate permission check is performed (criterion 14).
    """
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            await set_rls_user_context(session, principal.account_id, principal.org_role)

            # Load the check and the live gate (404 when either is missing)
            await _load_check_or_404(session, check_id, principal)
            gate = await _load_live_gate_or_404(session, check_id, principal)
    except HTTPException:
        raise
    except ProgrammingError:
        _log.exception(_CODE_CHECKS_POLICY_GATE_GET)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_FEATURE_NOT_AVAILABLE,
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, "checks.get_policy_gate")
        _log.exception(_CODE_CHECKS_POLICY_GATE_GET)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=MSG_DB_OPERATION_FAILED,
        ) from None
    except Exception:
        _log.exception(
            "policy_gate.get_error",
            extra={"org_id": str(principal.organisation_id), "check_id": str(check_id)},
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="An unexpected error occurred while fetching the policy gate.",
        ) from None

    return PolicyGateResponse(
        id=gate.id,
        check_id=gate.check_id,
        action=gate.action,
        evaluation_mode=gate.evaluation_mode,
        version=gate.version,
        pre_version_raw=gate.pre_version_raw,
        enabled=gate.enabled,
        enabled_at=gate.enabled_at,
        disabled_at=gate.disabled_at,
    )


@router.post(
    "/checks",
    status_code=status.HTTP_201_CREATED,
    dependencies=[
        Depends(audited("check_definition_created", "check_definition", principal_dep=get_current_tenant_user)),
        Depends(deny_break_glass_mint),
    ],
    responses={
        403: {"description": "Forbidden"},
        404: {"description": "Not Found"},
        409: {"description": "Conflict"},
        500: {"description": "Internal Server Error"},
        501: {"description": "Not Implemented"},
        503: {"description": "Service Unavailable"},
    },
)
@handle_db_errors(_CODE_CHECKS_CREATE_CHECK_DEFINITION)
async def create_check_definition(
    req: CreateCheckRequest,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_CHECK_DEFINITION_CREATE),
) -> dict[str, Any]:
    """Create a new check definition.

    Operator or admin only (FAR-735). The check definition is scoped to the
    caller's organisation.
    """
    _assert_check_definition_write_role(principal, "create")

    _validate_guardrail_request(
        check_type=req.check_type,
        config_json=req.config_json,
    )

    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            await set_rls_user_context(session, principal.account_id, principal.org_role)

            pipeline = (
                await session.execute(
                    select(Pipeline).where(
                        Pipeline.id == req.pipeline_id,
                        Pipeline.organisation_id == principal.organisation_id,
                    )
                )
            ).scalar_one_or_none()
            if pipeline is None:
                raise HTTPException(status_code=404, detail=MSG_PIPELINE_NOT_FOUND)

            # The shared check writer also creates a PolicyGate for node-scoped
            # checks; do not let the broader check permission silently grant that
            # second mutation.
            if req.node_id is not None:
                _require_gate_action_permission(principal, permission=_PERMISSION_GATE_CREATE)

            try:
                check_row = await create_or_update_check(
                    session,
                    org_id=principal.organisation_id,
                    account_id=principal.account_id,
                    pipeline_id=req.pipeline_id,
                    node_id=req.node_id,
                    name=req.name,
                    check_type=req.check_type,
                    config_json=req.config_json,
                    failure_behaviour="warn",
                    pass_threshold=req.pass_threshold,
                    suite_id=req.suite_id,
                    write_options=CheckWriteOptions(
                        # FAR-939 chunk 12: fresh create — automatic (current
                        # behaviour). The mode is authored via the dedicated
                        # gate routes.
                        evaluation_mode="automatic",
                    ),
                )
            except PolicyGateBindingViolationError as exc:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"PolicyGate binding violation: {exc}",
                ) from exc
            # Map Check row to the legacy response shape
            check_def = _check_def_to_dict(check_row)
    except HTTPException:
        raise
    except IntegrityError:
        _log.exception(_CODE_CHECKS_CREATE_CHECK_DEFINITION)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Check definition references a resource that does not exist.",
        ) from None
    except ProgrammingError:
        _log.exception(_CODE_CHECKS_CREATE_CHECK_DEFINITION)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_FEATURE_NOT_AVAILABLE,
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, "checks.create_check_definition")
        _log.exception(_CODE_CHECKS_CREATE_CHECK_DEFINITION)
        _log.warning("checks.create_check_definition_db_error", extra={"org_id": str(principal.organisation_id)})
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=MSG_DB_OPERATION_FAILED,
        ) from None
    except Exception:
        _log.exception("checks.create_check_definition_error", extra={"org_id": str(principal.organisation_id)})
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="An unexpected error occurred while creating the check definition.",
        ) from None

    return check_def


# ---------------------------------------------------------------------------
# Check Definition CRUD
# ---------------------------------------------------------------------------


@router.get("/checks")
@handle_db_errors(_CODE_CHECKS_LIST_CHECK_DEFINITIONS)
async def list_check_definitions(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    pipeline_id: uuid.UUID | None = None,
    check_type: str | None = Query(None, pattern=_CHECK_TYPE_PATTERN),
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_CHECK_LIST),
) -> CheckDefinitionListResponse:
    """List check definitions for the caller's organisation.

    Reads from the ``checks`` table.  The ``failure_behaviour`` field is not
    returned in the response — it is an internal column used by the pipeline
    engine only.
    """
    validate_page(page)
    from sqlalchemy import func as sa_func

    conditions = [
        Check.organisation_id == principal.organisation_id,
        Check.deleted_at.is_(None),
    ]
    if pipeline_id:
        conditions.append(Check.pipeline_id == pipeline_id)
    if check_type:
        conditions.append(Check.check_type == check_type)

    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            await set_rls_user_context(session, principal.account_id, principal.org_role)

            total_q = select(sa_func.count(Check.id)).where(*conditions)
            total = (await session.execute(total_q)).scalar() or 0

            q = select(Check).where(*conditions).order_by(Check.created_at.desc()).offset((page - 1) * page_size).limit(page_size)
            rows = (await session.execute(q)).scalars().all()
    except HTTPException:
        raise
    except IntegrityError:
        _log.exception(_CODE_CHECKS_LIST_CHECK_DEFINITIONS)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=MSG_RESOURCE_ALREADY_EXISTS,
        ) from None
    except ProgrammingError:
        _log.exception(_CODE_CHECKS_LIST_CHECK_DEFINITIONS)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_FEATURE_NOT_AVAILABLE,
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, "checks.list_check_definitions")
        _log.exception(_CODE_CHECKS_LIST_CHECK_DEFINITIONS)
        _log.warning("checks.list_check_definitions_db_error", extra={"org_id": str(principal.organisation_id)})
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=MSG_DB_OPERATION_FAILED,
        ) from None
    except Exception:
        _log.exception("checks.list_check_definitions_error", extra={"org_id": str(principal.organisation_id)})
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="An unexpected error occurred while listing check definitions.",
        ) from None

    mask_guardrail_internals = principal.org_role != "admin"
    return CheckDefinitionListResponse(
        items=[CheckDefinitionResponse(**_check_def_to_dict(d, mask_guardrail_internals=mask_guardrail_internals)) for d in rows],
        total=total,
        page=page,
        page_size=page_size,
    )


# ---------------------------------------------------------------------------
# GET /api/v1/checks/coverage  (must be before /checks/{check_id} to avoid conflict)
# ---------------------------------------------------------------------------


@router.get(
    "/checks/coverage",
    status_code=status.HTTP_200_OK,
    responses={
        404: {"description": "Not Found"},
        409: {"description": "Conflict"},
        500: {"description": "Internal Server Error"},
        501: {"description": "Not Implemented"},
        503: {"description": "Service Unavailable"},
    },
)
@handle_db_errors(_CODE_CHECKS_CHECK_COVERAGE)
async def check_coverage(
    pipeline_id: uuid.UUID = Query(..., description="Pipeline ID"),
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_CHECK_LIST),
) -> dict[str, Any]:
    """Return check coverage map for a pipeline."""
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            await set_rls_user_context(session, principal.account_id, principal.org_role)

            pipeline = (
                await session.execute(
                    select(Pipeline).where(
                        Pipeline.id == pipeline_id,
                        Pipeline.organisation_id == principal.organisation_id,
                    )
                )
            ).scalar_one_or_none()
            if pipeline is None:
                raise HTTPException(status_code=404, detail=MSG_PIPELINE_NOT_FOUND)

            nodes_raw = pipeline.graph_nodes_json or []
            node_ids = [str(n.get("id")) for n in nodes_raw if n.get("id")]

            # FAR-1729: read live ``checks`` rows (the storage source since the
            # 0254 cutover) — the frozen ``check_definitions`` snapshot stops at
            # the cutover, so post-cutover definitions would be invisible here.
            check_defs_rows = (
                (
                    await session.execute(
                        select(Check).where(
                            Check.pipeline_id == pipeline_id,
                            Check.organisation_id == principal.organisation_id,
                            Check.node_id.in_([uuid.UUID(nid) for nid in node_ids if nid]),
                            Check.deleted_at.is_(None),
                        )
                    )
                )
                .scalars()
                .all()
            )
    except HTTPException:
        raise
    except IntegrityError:
        _log.exception(_CODE_CHECKS_CHECK_COVERAGE)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=MSG_RESOURCE_ALREADY_EXISTS,
        ) from None
    except ProgrammingError:
        _log.exception(_CODE_CHECKS_CHECK_COVERAGE)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_FEATURE_NOT_AVAILABLE,
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, "checks.check_coverage")
        _log.exception(_CODE_CHECKS_CHECK_COVERAGE)
        _log.warning("checks.check_coverage_db_error", extra={"org_id": str(principal.organisation_id)})
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=MSG_DB_OPERATION_FAILED,
        ) from None
    except Exception:
        _log.exception("checks.check_coverage_error", extra={"org_id": str(principal.organisation_id)})
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="An unexpected error occurred while computing check coverage.",
        ) from None

    check_count_by_node: dict[str, int] = {}
    for ed in check_defs_rows:
        nid = str(ed.node_id)
        check_count_by_node[nid] = check_count_by_node.get(nid, 0) + 1

    covered_count = 0
    nodes_result: list[dict[str, Any]] = []
    for n in nodes_raw:
        nid = str(n.get("id") or "")
        name = n.get("name") or n.get("label", "") or nid
        count = check_count_by_node.get(nid, 0)
        has_checks = count > 0
        if has_checks:
            covered_count += 1
        nodes_result.append(
            {
                "node_id": nid,
                "name": name,
                "has_checks": has_checks,
                "check_count": count,
            }
        )

    total = len(nodes_result)
    pct = round(covered_count / total * 100, 1) if total else 0.0

    return {
        "nodes": nodes_result,
        "summary": {
            "total_nodes": total,
            "covered_nodes": covered_count,
            "uncovered_nodes": total - covered_count,
            "coverage_pct": pct,
        },
    }


# ---------------------------------------------------------------------------
# GET /api/v1/checks/leaderboard  (must be before /checks/{check_id} to avoid
# the literal "leaderboard" segment being parsed as a {check_id} uuid)
# ---------------------------------------------------------------------------


@router.get(
    "/checks/leaderboard",
    status_code=status.HTTP_200_OK,
    responses={
        404: {"description": "Not Found"},
        409: {"description": "Conflict"},
        500: {"description": "Internal Server Error"},
        501: {"description": "Not Implemented"},
        503: {"description": "Service Unavailable"},
    },
)
@handle_db_errors(_CODE_CHECKS_LEADERBOARD)
async def check_leaderboard(
    group_by: str = Query("pipeline", pattern="^(pipeline|node|agent)$"),
    days: int = Query(CHECK_LEADERBOARD_DEFAULT_DAYS, ge=1, le=CHECK_LEADERBOARD_MAX_DAYS),
    check_id: uuid.UUID | None = None,
    pipeline_id: uuid.UUID | None = None,
    node_id: uuid.UUID | None = None,
    model_backend_id: uuid.UUID | None = None,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_CHECK_LIST),
) -> dict[str, Any]:
    """Return a per-axis leaderboard ranked by aggregate pass-rate (FAR-378).

    A pure read-model over the ``CheckSuiteRun``/``check_results`` data. The axis is
    ``pipeline`` | ``node`` | ``agent`` (the model backend that produced the
    output). Pass-rate is computed from the ``passed`` boolean ONLY — raw
    ``score`` is never compared across differing ``check_type``; each axis entry
    carries a per-``check_type`` partition (``by_type``) so a mixed-type suite is
    never ranked on a raw score. Org-scoped: every query carries the explicit
    ``organisation_id`` predicate.
    """
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            await set_rls_user_context(session, principal.account_id, principal.org_role)

            statement, params = build_check_leaderboard_query(
                org_id=principal.organisation_id,
                group_by=group_by,
                days=days,
                check_id=check_id,
                pipeline_id=pipeline_id,
                node_id=node_id,
                model_backend_id=model_backend_id,
            )
            rows = (await session.execute(text(statement), params)).all()
    except HTTPException:
        raise
    except IntegrityError:
        _log.exception(_CODE_CHECKS_LEADERBOARD)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=MSG_RESOURCE_ALREADY_EXISTS,
        ) from None
    except ProgrammingError:
        _log.exception(_CODE_CHECKS_LEADERBOARD)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_FEATURE_NOT_AVAILABLE,
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, "checks.check_leaderboard")
        _log.exception(_CODE_CHECKS_LEADERBOARD)
        _log.warning("checks.leaderboard_db_error", extra={"org_id": str(principal.organisation_id)})
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=MSG_DB_OPERATION_FAILED,
        ) from None
    except Exception:
        _log.exception("checks.leaderboard_error", extra={"org_id": str(principal.organisation_id)})
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="An unexpected error occurred while computing the check leaderboard.",
        ) from None

    entries = aggregate_check_leaderboard(rows, group_by=group_by)
    return {"group_by": group_by, "days": days, "entries": entries}


# ---------------------------------------------------------------------------
# GET /api/v1/checks/{check_id}/timeseries
# ---------------------------------------------------------------------------


@router.get(
    "/checks/{check_id}/timeseries",
    status_code=status.HTTP_200_OK,
    responses={
        404: {"description": "Not Found"},
        409: {"description": "Conflict"},
        500: {"description": "Internal Server Error"},
        501: {"description": "Not Implemented"},
        503: {"description": "Service Unavailable"},
    },
)
@handle_db_errors(_CODE_CHECKS_TIMESERIES)
async def check_timeseries(
    check_id: uuid.UUID,
    days: int = Query(CHECK_LEADERBOARD_DEFAULT_DAYS, ge=1, le=CHECK_LEADERBOARD_MAX_DAYS),
    pipeline_id: uuid.UUID | None = None,
    node_id: uuid.UUID | None = None,
    model_backend_id: uuid.UUID | None = None,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_CHECK_LIST),
) -> dict[str, Any]:
    """Return a day-bucketed pass-rate time-series for a single check (FAR-378).

    Zeros the day grid from the window start through today so the series is
    continuous; an absent day is emitted with ``total=0`` and ``pass_rate=None``
    (never ``0.0``). Carries a cross-pipeline rollup (``pipelines``) and a
    window ``summary``. Pass-rate is computed from ``passed`` only, partitioned
    by ``check_type``.
    """
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            await set_rls_user_context(session, principal.account_id, principal.org_role)

            # FAR-1729: the exists/name lookup must read ``checks`` — checking
            # the frozen ``check_definitions`` snapshot 404s every post-cutover
            # check even though its results exist.
            check_def = (
                await session.execute(
                    include_soft_deleted(
                        select(Check).where(
                            Check.id == check_id,
                            Check.organisation_id == principal.organisation_id,
                        )
                    )
                )
            ).scalar_one_or_none()
            if check_def is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_MSG_CHECK_DEFINITION_NOT_FOUND)

            statement, params = build_check_timeseries_query(
                org_id=principal.organisation_id,
                check_id=check_id,
                days=days,
                pipeline_id=pipeline_id,
                node_id=node_id,
                model_backend_id=model_backend_id,
            )
            rows = (await session.execute(text(statement), params)).all()

            pipeline_statement, pipeline_params = build_check_pipelines_query(
                org_id=principal.organisation_id,
                check_id=check_id,
                days=days,
                node_id=node_id,
                model_backend_id=model_backend_id,
            )
            pipeline_rows = (await session.execute(text(pipeline_statement), pipeline_params)).all()
    except HTTPException:
        raise
    except IntegrityError:
        _log.exception(_CODE_CHECKS_TIMESERIES)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=MSG_RESOURCE_ALREADY_EXISTS,
        ) from None
    except ProgrammingError:
        _log.exception(_CODE_CHECKS_TIMESERIES)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_FEATURE_NOT_AVAILABLE,
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, "checks.check_timeseries")
        _log.exception(_CODE_CHECKS_TIMESERIES)
        _log.warning("checks.timeseries_db_error", extra={"org_id": str(principal.organisation_id)})
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=MSG_DB_OPERATION_FAILED,
        ) from None
    except Exception:
        _log.exception("checks.timeseries_error", extra={"org_id": str(principal.organisation_id)})
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="An unexpected error occurred while computing the check time-series.",
        ) from None

    since = datetime.now(UTC) - timedelta(days=days)
    buckets = bucket_check_timeseries(rows, since=since)
    summary = summarise_check_timeseries(buckets)
    pipelines = [{"pipeline_id": str(r.pipeline_id), "pipeline_name": r.pipeline_name} for r in pipeline_rows if r.pipeline_id is not None]
    return {
        "check_id": str(check_id),
        "check_name": check_def.name,
        "days": days,
        "buckets": buckets,
        "summary": summary,
        "pipelines": pipelines,
    }


# ---------------------------------------------------------------------------
# GET /api/v1/check-coverage-gap  (FAR-381) — the check-suite insufficiency signal
# ---------------------------------------------------------------------------


@router.get(
    "/check-coverage-gap",
    status_code=status.HTTP_200_OK,
    responses={
        409: {"description": "Conflict"},
        422: {"description": "Unprocessable Entity"},
        500: {"description": "Internal Server Error"},
        501: {"description": "Not Implemented"},
        503: {"description": "Service Unavailable"},
    },
)
@handle_db_errors(_CODE_CHECKS_COVERAGE_GAP)
async def check_coverage_gap(
    variant_group_id: uuid.UUID | None = Query(None, description="Scope to a variant group"),
    batch_id: uuid.UUID | None = Query(None, description="Scope to a single fired batch"),
    min_runs: int = Query(DEFAULT_MIN_RUNS, ge=1, description="Minimum run count before a signal is emitted"),
    threshold: float = Query(
        DEFAULT_DIVERGENCE_THRESHOLD,
        ge=0.0,
        le=1.0,
        description="Variant-divergence threshold above which variants count as genuinely differing",
    ),
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_CHECK_LIST),
) -> dict[str, Any]:
    """Return the check coverage-gap signal for a batch or variant group (FAR-381).

    A pure read-model over the ``VariantGroup -> Run -> CheckResult`` lineage.
    Emits a per-check verdict only once at least ``min_runs`` terminal runs carry
    check data (statistical significance — llm-judge scores are high-variance),
    and only when variant outputs diverged past ``threshold`` while that check
    could not differentiate them. A gap routes to ``recommended_action =
    "improve_checks"`` (the check suite is the problem, not the variants); all
    other cases are ``"ok"``. Org-scoped (explicit ``organisation_id`` predicate
    on every query; ``set_rls_org`` remains defense-in-depth).
    """
    if variant_group_id is None and batch_id is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Provide a variant_group_id or batch_id to scope the coverage-gap signal.",
        )

    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            await set_rls_user_context(session, principal.account_id, principal.org_role)
            summary = await compute_coverage_gap(
                session,
                org_id=principal.organisation_id,
                batch_id=batch_id,
                variant_group_id=variant_group_id,
                min_runs=min_runs,
                divergence_threshold=threshold,
            )
    except HTTPException:
        raise
    except IntegrityError:
        _log.exception(_CODE_CHECKS_COVERAGE_GAP)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=MSG_RESOURCE_ALREADY_EXISTS,
        ) from None
    except ProgrammingError:
        _log.exception(_CODE_CHECKS_COVERAGE_GAP)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_FEATURE_NOT_AVAILABLE,
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, "checks.check_coverage_gap")
        _log.exception(_CODE_CHECKS_COVERAGE_GAP)
        _log.warning("checks.coverage_gap_db_error", extra={"org_id": str(principal.organisation_id)})
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=MSG_DB_OPERATION_FAILED,
        ) from None
    except Exception:
        _log.exception("checks.coverage_gap_error", extra={"org_id": str(principal.organisation_id)})
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="An unexpected error occurred while computing the check coverage-gap signal.",
        ) from None

    return summary.to_dict()


@router.put(
    "/checks/suites/{suite_id}/alerting",
    status_code=status.HTTP_200_OK,
    responses={
        403: {"description": "Forbidden"},
        404: {"description": "Not Found"},
        409: {"description": "Conflict"},
        500: {"description": "Internal Server Error"},
        501: {"description": "Not Implemented"},
        503: {"description": "Service Unavailable"},
    },
    dependencies=[Depends(audited("check_suite_alerting_updated", "check_suite", principal_dep=get_current_tenant_user))],
)
@handle_db_errors(_CODE_CHECKS_SUITE_ALERTING)
async def update_suite_alerting(
    suite_id: uuid.UUID,
    req: CheckSuiteAlertingRequest,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_CHECK_DEFINITION_UPDATE),
    _: TenantPrincipal = require_team_membership_or_admin(resolve_check_suite_team_scope),
) -> CheckSuiteAlertingResponse:
    """Configure regression alerting for a check suite (FAR-379).

    Admin only. Sets the suite's ``baseline_window`` / ``minimum_delta`` /
    ``cooldown`` so the Alerting layer knows WHEN and HOW OFTEN to page: a
    regression must exceed ``minimum_delta``, and after it fires the suite is
    silent for ``cooldown`` minutes. ``baseline_window`` controls how many of
    the most-recent completed same-tuple prior runs form the comparison baseline
    (``N`` — a rolling N-run baseline; NULL — single-latest). A NULL
    ``baseline_window`` does NOT disable alerting: the window widens the baseline
    but whether to alert is always governed by the comparison result and
    ``minimum_delta``. Additive/non-breaking — every field is optional, and NULL
    clears that field.

    The suite is looked up org-scoped (a cross-org suite can never be
    configured). NULL values are persisted as NULL, wiping the config.
    """
    if principal.org_role != "admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only admins can update check suites")

    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            await set_rls_user_context(session, principal.account_id, principal.org_role)
            suite = (
                await session.execute(
                    select(CheckSuite).where(
                        CheckSuite.id == suite_id,
                        CheckSuite.organisation_id == principal.organisation_id,
                    )
                )
            ).scalar_one_or_none()
            if suite is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_MSG_CHECK_SUITE_NOT_FOUND)

            updates = req.model_dump(exclude_unset=True)
            for key in ("baseline_window", "minimum_delta", "cooldown"):
                if key in updates:
                    setattr(suite, key, updates[key])
            await session.flush()
    except HTTPException:
        raise
    except IntegrityError:
        _log.exception(_CODE_CHECKS_SUITE_ALERTING)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Update would violate a constraint.",
        ) from None
    except ProgrammingError:
        _log.exception(_CODE_CHECKS_SUITE_ALERTING)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_FEATURE_NOT_AVAILABLE,
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, "checks.update_suite_alerting")
        _log.exception(_CODE_CHECKS_SUITE_ALERTING)
        _log.warning("checks.suite_alerting_db_error", extra={"org_id": str(principal.organisation_id)})
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=MSG_DB_OPERATION_FAILED,
        ) from None
    except Exception:
        _log.exception("checks.suite_alerting_error", extra={"org_id": str(principal.organisation_id)})
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="An unexpected error occurred while updating check suite alerting.",
        ) from None

    return CheckSuiteAlertingResponse(
        suite_id=suite.id,
        baseline_window=suite.baseline_window,
        minimum_delta=float(suite.minimum_delta) if suite.minimum_delta is not None else None,
        cooldown=suite.cooldown,
    )


# ---------------------------------------------------------------------------
# Check Dataset CRUD (FAR-947: team-scope gates)
# ---------------------------------------------------------------------------


class CreateCheckDatasetRequest(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    workspace_id: uuid.UUID | None = None
    owner_team_id: uuid.UUID | None = None
    visibility: str = Field(default="org", pattern=_VISIBILITY_PATTERN)


class UpdateCheckDatasetRequest(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=255)
    owner_team_id: uuid.UUID | None = None
    visibility: str | None = Field(None, pattern=_VISIBILITY_PATTERN)


class CheckDatasetResponse(BaseModel):
    id: uuid.UUID
    name: str
    version: int
    owner_team_id: uuid.UUID | None = None
    visibility: str = "org"
    workspace_id: uuid.UUID | None = None
    organisation_id: uuid.UUID
    created_at: Any = None
    updated_at: Any = None


class CheckDatasetListResponse(BaseModel):
    items: list[CheckDatasetResponse]
    total: int
    page: int
    page_size: int


def _check_dataset_response(dataset: CheckDataset) -> CheckDatasetResponse:
    """Serialise an :class:`CheckDataset` row for API responses."""
    return CheckDatasetResponse(
        id=dataset.id,
        name=dataset.name,
        version=dataset.version,
        owner_team_id=dataset.owner_team_id,
        visibility=dataset.visibility,
        workspace_id=dataset.workspace_id,
        organisation_id=dataset.organisation_id,
        created_at=_iso_or_none(dataset.created_at),
        updated_at=_iso_or_none(dataset.updated_at),
    )


_CODE_CHECK_DATASETS_CREATE = "checks.create_check_dataset"
_CODE_CHECK_DATASETS_LIST = "checks.list_check_datasets"
_CODE_CHECK_DATASETS_GET = "checks.get_check_dataset"
_CODE_CHECK_DATASETS_UPDATE = "checks.update_check_dataset"
_CODE_CHECK_DATASETS_DELETE = "checks.delete_check_dataset"
_MSG_CHECK_DATASET_NOT_FOUND = "Check dataset not found"


@router.post(
    "/check-datasets",
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(audited("check_dataset_created", "check_dataset", principal_dep=get_current_tenant_user))],
)
@handle_db_errors(_CODE_CHECK_DATASETS_CREATE)
async def create_check_dataset(
    req: CreateCheckDatasetRequest,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_CHECK_DEFINITION_CREATE),
) -> CheckDatasetResponse:
    if principal.org_role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only admins can create check datasets",
        )
    workspace_id = require_workspace_id(req.workspace_id)
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            await set_rls_user_context(session, principal.account_id, principal.org_role)
            await require_workspace_open(
                session,
                workspace_id=workspace_id,
                org_id=principal.organisation_id,
                account_id=principal.account_id,
                org_role=principal.org_role,
            )
            await validate_owner_team_for_create(session, principal, req.owner_team_id)
            dataset = CheckDataset(
                organisation_id=principal.organisation_id,
                workspace_id=workspace_id,
                name=req.name,
                owner_team_id=req.owner_team_id,
                visibility=req.visibility,
                version=1,
            )
            session.add(dataset)
            await session.flush()
    except HTTPException:
        raise
    except IntegrityError:
        _log.exception(_CODE_CHECK_DATASETS_CREATE)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Check dataset name already exists in this organisation.",
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, "checks.create_check_dataset")
        _log.exception(_CODE_CHECK_DATASETS_CREATE)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=MSG_DB_OPERATION_FAILED,
        ) from None

    return _check_dataset_response(dataset)


@router.get("/check-datasets")
@handle_db_errors(_CODE_CHECK_DATASETS_LIST)
async def list_check_datasets(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    workspace_id: uuid.UUID | None = Query(default=None),
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_CHECK_LIST),
) -> CheckDatasetListResponse:
    validate_page(page)
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            await set_rls_user_context(session, principal.account_id, principal.org_role)
            if workspace_id is not None:
                await require_workspace_open(
                    session,
                    workspace_id=workspace_id,
                    org_id=principal.organisation_id,
                    account_id=principal.account_id,
                    org_role=principal.org_role,
                )

            from sqlalchemy import func as sa_func

            total_q = select(sa_func.count(CheckDataset.id)).where(
                CheckDataset.organisation_id == principal.organisation_id,
                CheckDataset.deleted_at.is_(None),
            )
            q = select(CheckDataset).where(
                CheckDataset.organisation_id == principal.organisation_id,
                CheckDataset.deleted_at.is_(None),
            )
            if workspace_id is not None:
                total_q = total_q.where(CheckDataset.workspace_id == workspace_id)
                q = q.where(CheckDataset.workspace_id == workspace_id)
            total = (await session.execute(total_q)).scalar() or 0
            q = q.order_by(CheckDataset.created_at.desc()).offset((page - 1) * page_size).limit(page_size)
            rows = (await session.execute(q)).scalars().all()
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, "checks.list_check_datasets")
        _log.exception(_CODE_CHECK_DATASETS_LIST)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=MSG_DB_OPERATION_FAILED,
        ) from None

    return CheckDatasetListResponse(
        items=[_check_dataset_response(d) for d in rows],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.get("/check-datasets/{dataset_id}")
@handle_db_errors(_CODE_CHECK_DATASETS_GET)
async def get_check_dataset(
    dataset_id: uuid.UUID,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_CHECK_LIST),
    _: TenantPrincipal = require_team_membership_or_admin(resolve_check_dataset_team_scope),
) -> CheckDatasetResponse:
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            await set_rls_user_context(session, principal.account_id, principal.org_role)
            result = await session.execute(
                select(CheckDataset).where(
                    CheckDataset.id == dataset_id,
                    CheckDataset.organisation_id == principal.organisation_id,
                    CheckDataset.deleted_at.is_(None),
                )
            )
            dataset = result.scalar_one_or_none()
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, "checks.get_check_dataset")
        _log.exception(_CODE_CHECK_DATASETS_GET)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=MSG_DB_OPERATION_FAILED,
        ) from None

    if dataset is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_MSG_CHECK_DATASET_NOT_FOUND)
    return _check_dataset_response(dataset)


@router.patch(
    "/check-datasets/{dataset_id}",
    dependencies=[Depends(audited("check_dataset_updated", "check_dataset", principal_dep=get_current_tenant_user))],
)
@handle_db_errors(_CODE_CHECK_DATASETS_UPDATE)
async def update_check_dataset(
    dataset_id: uuid.UUID,
    req: UpdateCheckDatasetRequest,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_CHECK_DEFINITION_UPDATE),
    _: TenantPrincipal = require_team_membership_or_admin(resolve_check_dataset_team_scope),
) -> CheckDatasetResponse:
    if principal.org_role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only admins can update check datasets",
        )
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            await set_rls_user_context(session, principal.account_id, principal.org_role)
            result = await session.execute(
                select(CheckDataset).where(
                    CheckDataset.id == dataset_id,
                    CheckDataset.organisation_id == principal.organisation_id,
                    CheckDataset.deleted_at.is_(None),
                )
            )
            dataset = result.scalar_one_or_none()
            if dataset is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_MSG_CHECK_DATASET_NOT_FOUND)

            updates = req.model_dump(exclude_unset=True)
            for key, value in updates.items():
                setattr(dataset, key, value)
            await session.flush()
    except HTTPException:
        raise
    except IntegrityError:
        _log.exception(_CODE_CHECK_DATASETS_UPDATE)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Check dataset name already exists in this organisation.",
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, "checks.update_check_dataset")
        _log.exception(_CODE_CHECK_DATASETS_UPDATE)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=MSG_DB_OPERATION_FAILED,
        ) from None

    return _check_dataset_response(dataset)


@router.delete(
    "/check-datasets/{dataset_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[
        Depends(
            audited("check_dataset_deleted", "check_dataset", principal_dep=get_current_tenant_user, fail_closed=True),
            scope="function",  # NOSONAR python:S930 - valid FastAPI Depends() kwarg; bundled signature is stale
        )
    ],
)
@handle_db_errors(_CODE_CHECK_DATASETS_DELETE)
async def delete_check_dataset(
    dataset_id: uuid.UUID,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_CHECK_DEFINITION_DELETE),
    _: TenantPrincipal = require_team_membership_or_admin(resolve_check_dataset_team_scope),
) -> None:
    if principal.org_role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only admins can delete check datasets",
        )
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            await set_rls_user_context(session, principal.account_id, principal.org_role)
            result = await session.execute(
                select(CheckDataset).where(
                    CheckDataset.id == dataset_id,
                    CheckDataset.organisation_id == principal.organisation_id,
                    CheckDataset.deleted_at.is_(None),
                )
            )
            dataset = result.scalar_one_or_none()
            if dataset is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_MSG_CHECK_DATASET_NOT_FOUND)
            dataset.deleted_at = datetime.now(UTC)
            dataset.deleted_by = principal.account_id
    except HTTPException:
        raise
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, "checks.delete_check_dataset")
        _log.exception(_CODE_CHECK_DATASETS_DELETE)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=MSG_DB_OPERATION_FAILED,
        ) from None


# ---------------------------------------------------------------------------
# Check Suite CRUD (FAR-947: team-scope gates)
# ---------------------------------------------------------------------------


class CreateCheckSuiteRequest(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    workspace_id: uuid.UUID | None = None
    description: str | None = Field(None, max_length=2000)
    owner_team_id: uuid.UUID | None = None
    visibility: str = Field(default="org", pattern=_VISIBILITY_PATTERN)


class UpdateCheckSuiteRequest(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=255)
    description: str | None = None
    owner_team_id: uuid.UUID | None = None
    visibility: str | None = Field(None, pattern=_VISIBILITY_PATTERN)


class CheckSuiteResponse(BaseModel):
    id: uuid.UUID
    name: str
    description: str | None = None
    version: int = 1
    owner_team_id: uuid.UUID | None = None
    visibility: str = "org"
    workspace_id: uuid.UUID | None = None
    organisation_id: uuid.UUID
    check_definition_ids: list[uuid.UUID] = Field(default_factory=list)
    created_at: Any = None
    updated_at: Any = None


class CheckSuiteListResponse(BaseModel):
    items: list[CheckSuiteResponse]
    total: int
    page: int
    page_size: int


def _check_suite_response(suite: CheckSuite) -> CheckSuiteResponse:
    """Serialise an :class:`CheckSuite` row for API responses."""
    return CheckSuiteResponse(
        id=suite.id,
        name=suite.name,
        description=suite.description,
        version=suite.version,
        owner_team_id=suite.owner_team_id,
        visibility=suite.visibility,
        workspace_id=suite.workspace_id,
        organisation_id=suite.organisation_id,
        check_definition_ids=suite.check_definition_ids or [],
        created_at=_iso_or_none(suite.created_at),
        updated_at=_iso_or_none(suite.updated_at),
    )


_CODE_CHECK_SUITES_CREATE = "checks.create_check_suite"
_CODE_CHECK_SUITES_LIST = "checks.list_check_suites"
_CODE_CHECK_SUITES_GET = "checks.get_check_suite"
_CODE_CHECK_SUITES_UPDATE = "checks.update_check_suite"
_CODE_CHECK_SUITES_DELETE = "checks.delete_check_suite"
_MSG_CHECK_SUITE_NOT_FOUND_DETAIL = "Check suite not found"


@router.post(
    "/check-suites",
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(audited("check_suite_created", "check_suite", principal_dep=get_current_tenant_user))],
)
@handle_db_errors(_CODE_CHECK_SUITES_CREATE)
async def create_check_suite(
    req: CreateCheckSuiteRequest,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_CHECK_DEFINITION_CREATE),
) -> CheckSuiteResponse:
    if principal.org_role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only admins can create check suites",
        )
    workspace_id = require_workspace_id(req.workspace_id)
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            await set_rls_user_context(session, principal.account_id, principal.org_role)
            await require_workspace_open(
                session,
                workspace_id=workspace_id,
                org_id=principal.organisation_id,
                account_id=principal.account_id,
                org_role=principal.org_role,
            )
            await validate_owner_team_for_create(session, principal, req.owner_team_id)
            suite = CheckSuite(
                organisation_id=principal.organisation_id,
                workspace_id=workspace_id,
                name=req.name,
                description=req.description,
                owner_team_id=req.owner_team_id,
                visibility=req.visibility,
                version=1,
            )
            session.add(suite)
            await session.flush()
    except HTTPException:
        raise
    except IntegrityError:
        _log.exception(_CODE_CHECK_SUITES_CREATE)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Check suite with this name already exists in this organisation.",
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, "checks.create_check_suite")
        _log.exception(_CODE_CHECK_SUITES_CREATE)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=MSG_DB_OPERATION_FAILED,
        ) from None

    return _check_suite_response(suite)


@router.get("/check-suites")
@handle_db_errors(_CODE_CHECK_SUITES_LIST)
async def list_check_suites(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    workspace_id: uuid.UUID | None = Query(default=None),
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_CHECK_LIST),
) -> CheckSuiteListResponse:
    validate_page(page)
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            await set_rls_user_context(session, principal.account_id, principal.org_role)
            if workspace_id is not None:
                await require_workspace_open(
                    session,
                    workspace_id=workspace_id,
                    org_id=principal.organisation_id,
                    account_id=principal.account_id,
                    org_role=principal.org_role,
                )

            from sqlalchemy import func as sa_func

            total_q = select(sa_func.count(CheckSuite.id)).where(
                CheckSuite.organisation_id == principal.organisation_id,
            )
            q = select(CheckSuite).where(CheckSuite.organisation_id == principal.organisation_id)
            if workspace_id is not None:
                total_q = total_q.where(CheckSuite.workspace_id == workspace_id)
                q = q.where(CheckSuite.workspace_id == workspace_id)
            total = (await session.execute(total_q)).scalar() or 0
            q = q.order_by(CheckSuite.created_at.desc()).offset((page - 1) * page_size).limit(page_size)
            rows = (await session.execute(q)).scalars().all()
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, "checks.list_check_suites")
        _log.exception(_CODE_CHECK_SUITES_LIST)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=MSG_DB_OPERATION_FAILED,
        ) from None

    return CheckSuiteListResponse(
        items=[_check_suite_response(s) for s in rows],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.get("/check-suites/{suite_id}")
@handle_db_errors(_CODE_CHECK_SUITES_GET)
async def get_check_suite(
    suite_id: uuid.UUID,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_CHECK_LIST),
    _: TenantPrincipal = require_team_membership_or_admin(resolve_check_suite_team_scope),
) -> CheckSuiteResponse:
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            await set_rls_user_context(session, principal.account_id, principal.org_role)
            result = await session.execute(
                select(CheckSuite).where(
                    CheckSuite.id == suite_id,
                    CheckSuite.organisation_id == principal.organisation_id,
                )
            )
            suite = result.scalar_one_or_none()
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, "checks.get_check_suite")
        _log.exception(_CODE_CHECK_SUITES_GET)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=MSG_DB_OPERATION_FAILED,
        ) from None

    if suite is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_MSG_CHECK_SUITE_NOT_FOUND_DETAIL)
    return _check_suite_response(suite)


@router.patch(
    "/check-suites/{suite_id}",
    dependencies=[Depends(audited("check_suite_updated", "check_suite", principal_dep=get_current_tenant_user))],
)
@handle_db_errors(_CODE_CHECK_SUITES_UPDATE)
async def update_check_suite(
    suite_id: uuid.UUID,
    req: UpdateCheckSuiteRequest,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_CHECK_DEFINITION_UPDATE),
    _: TenantPrincipal = require_team_membership_or_admin(resolve_check_suite_team_scope),
) -> CheckSuiteResponse:
    if principal.org_role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only admins can update check suites",
        )
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            await set_rls_user_context(session, principal.account_id, principal.org_role)
            result = await session.execute(
                select(CheckSuite).where(
                    CheckSuite.id == suite_id,
                    CheckSuite.organisation_id == principal.organisation_id,
                )
            )
            suite = result.scalar_one_or_none()
            if suite is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_MSG_CHECK_SUITE_NOT_FOUND_DETAIL)

            updates = req.model_dump(exclude_unset=True)
            for key, value in updates.items():
                setattr(suite, key, value)
            await session.flush()
    except HTTPException:
        raise
    except IntegrityError:
        _log.exception(_CODE_CHECK_SUITES_UPDATE)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Check suite with this name already exists in this organisation.",
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, "checks.update_check_suite")
        _log.exception(_CODE_CHECK_SUITES_UPDATE)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=MSG_DB_OPERATION_FAILED,
        ) from None

    return _check_suite_response(suite)


@router.delete(
    "/check-suites/{suite_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[
        Depends(
            audited("check_suite_deleted", "check_suite", principal_dep=get_current_tenant_user, fail_closed=True),
            scope="function",  # NOSONAR python:S930 - valid FastAPI Depends() kwarg; bundled signature is stale
        )
    ],
)
@handle_db_errors(_CODE_CHECK_SUITES_DELETE)
async def delete_check_suite(
    suite_id: uuid.UUID,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_CHECK_DEFINITION_DELETE),
    _: TenantPrincipal = require_team_membership_or_admin(resolve_check_suite_team_scope),
) -> None:
    if principal.org_role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only admins can delete check suites",
        )
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            await set_rls_user_context(session, principal.account_id, principal.org_role)
            result = await session.execute(
                select(CheckSuite).where(
                    CheckSuite.id == suite_id,
                    CheckSuite.organisation_id == principal.organisation_id,
                )
            )
            suite = result.scalar_one_or_none()
            if suite is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_MSG_CHECK_SUITE_NOT_FOUND_DETAIL)
            await session.delete(suite)
    except HTTPException:
        raise
    except IntegrityError:
        _log.exception(_CODE_CHECK_SUITES_DELETE)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Cannot delete check suite: it is referenced by other resources.",
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, "checks.delete_check_suite")
        _log.exception(_CODE_CHECK_SUITES_DELETE)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=MSG_DB_OPERATION_FAILED,
        ) from None


@router.get("/checks/{check_id}")
@handle_db_errors(_CODE_CHECKS_GET_CHECK_DEFINITION)
async def get_check_definition(
    check_id: uuid.UUID,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_CHECK_LIST),
) -> dict[str, Any]:
    """Get a single check definition by ID.

    Reads from the ``checks`` table (chunk 3b cutover).  Includes
    soft-deleted rows for historical lookups.
    """
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            await set_rls_user_context(session, principal.account_id, principal.org_role)
            result = await session.execute(
                include_soft_deleted(
                    select(Check).where(
                        Check.id == check_id,
                        Check.organisation_id == principal.organisation_id,
                    )
                )
            )
            check_row = result.scalar_one_or_none()
    except HTTPException:
        raise
    except IntegrityError:
        _log.exception(_CODE_CHECKS_GET_CHECK_DEFINITION)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=MSG_RESOURCE_ALREADY_EXISTS,
        ) from None
    except ProgrammingError:
        _log.exception(_CODE_CHECKS_GET_CHECK_DEFINITION)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_FEATURE_NOT_AVAILABLE,
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, "checks.get_check_definition")
        _log.exception(_CODE_CHECKS_GET_CHECK_DEFINITION)
        _log.warning("checks.get_check_definition_db_error", extra={"org_id": str(principal.organisation_id)})
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=MSG_DB_OPERATION_FAILED,
        ) from None
    except Exception:
        _log.exception("checks.get_check_definition_error", extra={"org_id": str(principal.organisation_id)})
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="An unexpected error occurred while fetching the check definition.",
        ) from None
    if check_row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_MSG_CHECK_DEFINITION_NOT_FOUND)
    return _check_def_to_dict(check_row, mask_guardrail_internals=principal.org_role != "admin")


@router.put(
    "/checks/{check_id}",
    dependencies=[
        Depends(audited("check_definition_updated", "check_definition", principal_dep=get_current_tenant_user)),
        Depends(deny_break_glass_mint),
    ],
)
@handle_db_errors(_CODE_CHECKS_UPDATE_CHECK_DEFINITION)
async def update_check_definition(
    check_id: uuid.UUID,
    req: UpdateCheckRequest,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_CHECK_DEFINITION_UPDATE),
) -> dict[str, Any]:
    """Update a check definition. Operator or admin only (FAR-735).

    Reads from the ``checks`` table (chunk 3b cutover).  The update is
    persisted via ``create_or_update_check`` which handles version stamping
    and PolicyGate management internally.
    """
    _assert_check_definition_write_role(principal, "update")

    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            await set_rls_user_context(session, principal.account_id, principal.org_role)
            result = await session.execute(
                include_soft_deleted(
                    select(Check).where(
                        Check.id == check_id,
                        Check.organisation_id == principal.organisation_id,
                    )
                )
            )
            check_row = result.scalar_one_or_none()
            if check_row is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_MSG_CHECK_DEFINITION_NOT_FOUND)

            updates = req.model_dump(exclude_unset=True)
            new_type = updates.get("check_type", check_row.check_type)

            # Resolve current failure_behaviour from the PolicyGate (if any),
            # falling back to "warn" for guardrail-typed / suite-scoped checks.
            # failure_behaviour was retired from the public surface (FAR-1103
            # chunk 5a) — always use the current gate value.
            current_gate_result = await session.execute(
                select(PolicyGate).where(
                    PolicyGate.check_id == check_row.id,
                    PolicyGate.organisation_id == principal.organisation_id,
                    PolicyGate.deleted_at.is_(None),
                )
            )
            current_gate = current_gate_result.scalar_one_or_none()
            if current_gate is not None:
                _require_gate_action_permission(principal, permission=_PERMISSION_GATE_EDIT)
            elif updates.get("node_id", check_row.node_id) is not None:
                _require_gate_action_permission(principal, permission=_PERMISSION_GATE_CREATE)
            current_failure_behaviour = current_gate.action if current_gate is not None else "warn"
            # FAR-939 chunk 12: preserve the live gate's evaluation mode
            # across a check update — mirrors the failure_behaviour
            # preservation above (a check edit must not silently reset a
            # human-mode gate to automatic).
            current_evaluation_mode = current_gate.evaluation_mode if current_gate is not None else "automatic"

            new_config = updates.get("config_json", check_row.config_json)
            _validate_guardrail_request(
                check_type=new_type,
                config_json=new_config,
            )
            # Redirect to Check+PolicyGate via the shared helper — version
            # stamping and PolicyGate management are handled internally.
            try:
                check_row = await create_or_update_check(
                    session,
                    org_id=principal.organisation_id,
                    account_id=principal.account_id,
                    pipeline_id=check_row.pipeline_id,
                    node_id=updates.get("node_id", check_row.node_id),
                    name=updates.get("name") or check_row.name or "",
                    check_type=new_type,
                    config_json=new_config,
                    failure_behaviour=current_failure_behaviour,
                    pass_threshold=updates.get("pass_threshold", check_row.pass_threshold),
                    suite_id=updates.get("suite_id", check_row.suite_id),
                    write_options=CheckWriteOptions(
                        check_suite_id=updates.get("check_suite_id", getattr(check_row, "check_suite_id", None)),
                        existing_check_id=check_row.id,
                        evaluation_mode=current_evaluation_mode,
                    ),
                )
            except PolicyGateBindingViolationError as exc:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"PolicyGate binding violation: {exc}",
                ) from exc
    except HTTPException:
        raise
    except IntegrityError:
        _log.exception(_CODE_CHECKS_UPDATE_CHECK_DEFINITION)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Update would violate a constraint. Check that the referenced pipeline or suite exists.",
        ) from None
    except ProgrammingError:
        _log.exception(_CODE_CHECKS_UPDATE_CHECK_DEFINITION)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_FEATURE_NOT_AVAILABLE,
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, "checks.update_check_definition")
        _log.exception(_CODE_CHECKS_UPDATE_CHECK_DEFINITION)
        _log.warning("checks.update_check_definition_db_error", extra={"org_id": str(principal.organisation_id)})
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=MSG_DB_OPERATION_FAILED,
        ) from None
    except Exception:
        _log.exception("checks.update_check_definition_error", extra={"org_id": str(principal.organisation_id)})
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="An unexpected error occurred while updating the check definition.",
        ) from None

    return _check_def_to_dict(check_row)


async def _soft_delete_check_with_gate(
    session: AsyncSession,
    check_row: Check,
    *,
    principal: TenantPrincipal,
    now: datetime,
) -> None:
    """Stamp the check and its live PolicyGate (if any) as soft-deleted."""
    check_row.deleted_at = now
    check_row.deleted_by = principal.account_id
    # Soft-delete the live PolicyGate (if any) in the same transaction — no
    # orphaned gate enforcing silently.
    gate_result = await session.execute(
        select(PolicyGate).where(
            PolicyGate.check_id == check_row.id,
            PolicyGate.organisation_id == principal.organisation_id,
            PolicyGate.deleted_at.is_(None),
        )
    )
    gate = gate_result.scalar_one_or_none()
    if gate is not None:
        gate.deleted_at = now
        gate.deleted_by = principal.account_id


async def _append_check_delete_audit(
    session: AsyncSession,
    *,
    principal: TenantPrincipal,
    check_id: uuid.UUID,
    check_id_str: str,
    check_name: str | None,
    purge: bool,
    soft: bool,
) -> None:
    """Best-effort audit for a guardrail check delete (fail-open with log)."""
    try:
        await append_audit_event(
            session,
            org_id=principal.organisation_id,
            event_type="check_definition.soft_deleted" if soft else "check_definition.purged",
            actor_user_id=principal.account_id,
            resource_type="check_definition",
            resource_id=check_id,
            payload_json={"check_id": check_id_str, "name": check_name, "purge": purge},
        )
    except Exception:
        _log.exception(
            "checks.delete_check_definition_audit_failed",
            extra={"org_id": str(principal.organisation_id), "check_id": check_id_str},
        )


async def _delete_check_definition_in_tx(
    session: AsyncSession,
    *,
    principal: TenantPrincipal,
    check_id: uuid.UUID,
    purge: bool,
) -> None:
    """The delete/purge itself, inside the org-scoped transaction."""
    await set_rls_org(session, principal.organisation_id)
    await set_rls_user_context(session, principal.account_id, principal.org_role)
    result = await session.execute(
        include_soft_deleted(
            select(Check).where(
                Check.id == check_id,
                Check.organisation_id == principal.organisation_id,
            )
        )
    )
    check_row = result.scalar_one_or_none()
    if check_row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_MSG_CHECK_DEFINITION_NOT_FOUND)
    # Capture identity BEFORE any mutation — a hard-deleted ORM instance no
    # longer exposes attributes.
    check_id_str = str(check_row.id)
    check_name = check_row.name
    is_guardrail = check_row.check_type == "guardrail"
    soft = is_guardrail and not purge

    if soft:
        await _soft_delete_check_with_gate(session, check_row, principal=principal, now=datetime.now(UTC))
    else:
        # Hard-delete: PolicyGate cascades via ON DELETE CASCADE;
        # PolicyGateDecision rows block via RESTRICT (→ 409).
        await session.delete(check_row)

    # The two-step soft-delete audit applies to guardrail rows only — a
    # non-guardrail check keeps its hard delete (no audit event).
    if is_guardrail:
        await _append_check_delete_audit(
            session,
            principal=principal,
            check_id=check_id,
            check_id_str=check_id_str,
            check_name=check_name,
            purge=purge,
            soft=soft,
        )


@router.delete(
    "/checks/{check_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[
        Depends(
            audited("check_definition_deleted", "check_definition", principal_dep=get_current_tenant_user, fail_closed=True),
            scope="function",  # NOSONAR python:S930 - valid FastAPI Depends() kwarg; bundled signature is stale
        ),
        Depends(deny_break_glass_mint),
    ],
)
@handle_db_errors(_CODE_CHECKS_DELETE_CHECK_DEFINITION)
async def delete_check_definition(
    check_id: uuid.UUID,
    purge: bool = Query(False, description="Hard-remove a soft-deleted guardrail check definition (step 2)"),
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_CHECK_DEFINITION_DELETE),
) -> None:
    """Delete a check definition. Admin only.

    Reads from the ``checks`` table (chunk 3b cutover). Two-step soft-delete
    (FAR-309 PR B): a guardrail check is SOFT-deleted (``deleted_at`` /
    ``deleted_by`` stamped on ``Check`` and its live ``PolicyGate``, if any)
    instead of hard-removed. A second admin step (``?purge=true``) hard-removes
    soft-deleted rows — the ``PolicyGate`` cascades via ``ON DELETE CASCADE``,
    but ``PolicyGateDecision`` rows block hard-delete via RESTRICT (mapped to
    409). Non-guardrail checks keep their existing hard delete. Every
    soft-delete and purge writes an org-scoped audit event (best-effort
    fail-open-with-log — a failed audit never rolls back the delete).
    """
    if principal.org_role != "admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only admins can delete check definitions")

    try:
        async with session.begin():
            await _delete_check_definition_in_tx(
                session,
                principal=principal,
                check_id=check_id,
                purge=purge,
            )
    except HTTPException:
        raise
    except IntegrityError:
        _log.exception(_CODE_CHECKS_DELETE_CHECK_DEFINITION)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Cannot delete check: existing decision rows prevent removal (RESTRICT)",
        ) from None
    except ProgrammingError:
        _log.exception(_CODE_CHECKS_DELETE_CHECK_DEFINITION)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_FEATURE_NOT_AVAILABLE,
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, "checks.delete_check_definition")
        _log.exception(_CODE_CHECKS_DELETE_CHECK_DEFINITION)
        _log.warning("checks.delete_check_definition_db_error", extra={"org_id": str(principal.organisation_id)})
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=MSG_DB_OPERATION_FAILED,
        ) from None
    except Exception:
        _log.exception("checks.delete_check_definition_error", extra={"org_id": str(principal.organisation_id)})
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="An unexpected error occurred while deleting the check definition.",
        ) from None


class RunCheckResultResponse(BaseModel):
    """One check result row for a run, as serialised by ``list_run_checks``."""

    id: str
    run_id: str
    node_id: str | None
    check_id: str
    outcome: str
    passed: bool
    score: float | None
    detail: str | None
    error_code: str | None
    judge_confidence_kind: str | None
    evaluated_at: str | None
    resolution: str
    resolution_reason: str | None
    resolved_at: str | None
    resolved_by: str | None


class RunCheckListResponse(BaseModel):
    """Paginated check-result list for a run."""

    items: list[RunCheckResultResponse]
    total: int
    page: int
    page_size: int


@router.get("/runs/{run_id}/checks", status_code=status.HTTP_200_OK, response_model=RunCheckListResponse)
@handle_db_errors(_CODE_CHECKS_LIST_RUN_CHECKS)
async def list_run_checks(
    run_id: uuid.UUID,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    node_id: uuid.UUID | None = Query(None),
    check_id: uuid.UUID | None = Query(None),
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_CHECK_LIST),
) -> dict[str, Any]:
    """List all check results for a given run.

    Returns a paginated list of check results with the check definition name
    included for convenience. Requires the run to belong to the caller's
    organisation **and** to be inside the caller's team boundary (ADR 070 §4 —
    the check results are a run child reached by the run id).

    Optional query parameters ``node_id`` and ``check_id`` filter results
    by the evaluation's target node or check definition respectively. When
    omitted the response is identical to the unfiltered call.
    """
    validate_page(page)
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            await set_rls_user_context(session, principal.account_id, principal.org_role)

            run_result = await session.execute(
                select(Run).where(
                    Run.id == run_id,
                    Run.organisation_id == principal.organisation_id,
                )
            )
            run = run_result.scalar_one_or_none()
            if run is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=MSG_RUN_NOT_FOUND)
            # A child of another team's run must be refused exactly like the
            # run-detail family refuses the run itself: 404, never a boundary
            # error that confirms the run exists.
            if not await run_visible_to_principal(session, principal, run):
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=MSG_RUN_NOT_FOUND)

            from sqlalchemy import func as sa_func

            base_filters = [
                CheckResult.run_id == run_id,
                CheckResult.organisation_id == principal.organisation_id,
                non_guardrail_check_results_clause(),
            ]
            if node_id is not None:
                base_filters.append(CheckResult.node_id == node_id)
            if check_id is not None:
                base_filters.append(CheckResult.check_id == check_id)

            total_q = select(sa_func.count(CheckResult.id)).where(*base_filters)
            total = (await session.execute(total_q)).scalar() or 0

            offset = (page - 1) * page_size
            q = select(CheckResult).where(*base_filters).order_by(CheckResult.evaluated_at.desc()).offset(offset).limit(page_size)
            rows = (await session.execute(q)).scalars().all()
    except HTTPException:
        raise
    except IntegrityError:
        _log.exception(_CODE_CHECKS_LIST_RUN_CHECKS)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=MSG_RESOURCE_ALREADY_EXISTS,
        ) from None
    except ProgrammingError:
        _log.exception(_CODE_CHECKS_LIST_RUN_CHECKS)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_FEATURE_NOT_AVAILABLE,
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, "checks.list_run_checks")
        _log.exception(_CODE_CHECKS_LIST_RUN_CHECKS)
        _log.warning("checks.list_run_checks_db_error", extra={"org_id": str(principal.organisation_id)})
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=MSG_DB_OPERATION_FAILED,
        ) from None
    except Exception:
        _log.exception("checks.list_run_checks_error", extra={"org_id": str(principal.organisation_id)})
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="An unexpected error occurred while listing run check results.",
        ) from None

    return {
        "items": [
            {
                "id": str(r.id),
                "run_id": str(r.run_id),
                "node_id": str(r.node_id) if r.node_id else None,
                "check_id": str(r.check_id),
                "outcome": r.outcome,
                "passed": r.passed,
                "score": r.score,
                "detail": r.detail,
                "error_code": r.error_code,
                "judge_confidence_kind": r.judge_confidence_kind,
                "evaluated_at": r.evaluated_at.isoformat() if r.evaluated_at else None,
                # FAR-2028: Finding resolution fields
                "resolution": r.resolution,
                "resolution_reason": r.resolution_reason,
                "resolved_at": r.resolved_at.isoformat() if r.resolved_at else None,
                "resolved_by": str(r.resolved_by) if r.resolved_by else None,
            }
            for r in rows
        ],
        "total": total,
        "page": page,
        "page_size": page_size,
    }


# ---------------------------------------------------------------------------
# Request / response schemas for new endpoints
# ---------------------------------------------------------------------------


class CompareChecksRequest(BaseModel):
    run_id_a: uuid.UUID
    run_id_b: uuid.UUID


class CreateCheckFromRunRequest(BaseModel):
    run_id: uuid.UUID
    node_id: uuid.UUID
    # NOTE: ``guardrail`` is deliberately absent from the from-run vocabulary.
    # The from-run endpoint pre-populates a definition from run OUTPUT — a
    # guardrail is a deny-rule (regex pattern / json_schema) that cannot be
    # derived from a sample, and a stub config would be silently-inert
    # (fail-open) for a data-safety control. Guardrails are authored directly.
    check_type: str = Field(pattern=r"^(model_judge|regex|json_schema|custom_function)$")
    name: str = Field(min_length=1, max_length=255)


# ---------------------------------------------------------------------------
# Finding resolution schemas (FAR-2028)
# ---------------------------------------------------------------------------


class ResolveFindingRequest(BaseModel):
    model_config = {"extra": "forbid"}

    resolution: str = Field(pattern=_RESOLUTION_PATTERN)
    reason: str | None = Field(None, max_length=2000)


class ResolveFindingResponse(BaseModel):
    model_config = {"populate_by_name": True}

    id: uuid.UUID
    finding_id: uuid.UUID
    finding_source: str
    trigger_event_id: uuid.UUID | None = None
    check_id: uuid.UUID
    resolution: str
    resolution_reason: str | None = None
    resolved_at: str | None = None
    resolved_by: uuid.UUID | None = None


class AcceptanceRateResponse(BaseModel):
    model_config = {"populate_by_name": True}

    check_id: uuid.UUID
    acceptance_rate: float
    total_resolved: int
    window_days: int | None = None


class MutePolicyEvaluationResponse(BaseModel):
    model_config = {"populate_by_name": True}

    check_id: uuid.UUID
    should_mute: bool
    acceptance_rate: float
    total_outcomes: int
    threshold: float | None = None
    min_outcomes: int | None = None
    reason: str
    is_muted: bool


class MutePolicyConfigRequest(BaseModel):
    model_config = {"extra": "forbid"}

    mute_threshold: float | None = Field(None, ge=0.0, le=1.0)
    mute_min_outcomes: int | None = Field(None, ge=1)


class MutePolicyConfigResponse(BaseModel):
    model_config = {"populate_by_name": True}

    check_id: uuid.UUID
    is_muted: bool
    mute_threshold: float | None = None
    mute_min_outcomes: int | None = None
    acceptance_rate: float | None = None
    muted_at: str | None = None
    muted_by: uuid.UUID | None = None


async def _resolve_finding_record(
    session: AsyncSession,
    finding_id: uuid.UUID,
    req: ResolveFindingRequest,
    principal: TenantPrincipal,
) -> tuple[Any, uuid.UUID]:
    """Resolve a check result, falling back to a trigger-event finding."""
    try:
        finding = await resolve_finding_core(
            session,
            str(finding_id),
            req.resolution,
            req.reason,
            str(principal.account_id),
            str(principal.organisation_id),
        )
        return finding, finding.check_id
    except FindingResolutionError as resolution_error:
        if str(resolution_error) != _MSG_FINDING_NOT_FOUND:
            raise
        te_finding = await load_trigger_event_finding(
            session,
            str(finding_id),
            str(principal.organisation_id),
        )
        if te_finding is None:
            raise FindingResolutionError(_MSG_FINDING_NOT_FOUND) from None
        te_finding.resolution = req.resolution
        te_finding.resolution_reason = req.reason
        if req.resolution == "pending":
            te_finding.resolved_at = None
            te_finding.resolved_by = None
        else:
            te_finding.resolved_at = datetime.now(UTC)
            te_finding.resolved_by = principal.account_id
        await session.flush()
        return te_finding, te_finding.check_id


def _finding_source_fields(finding: Any) -> tuple[str, str | None]:
    """Return the public source and trigger-event id for a finding."""
    if isinstance(finding, TriggerEventFinding):
        return "trigger_event", str(finding.trigger_event_id)
    return "check_result", None


def _finding_response(
    finding_id: uuid.UUID,
    finding: Any,
    check_id: uuid.UUID,
) -> ResolveFindingResponse:
    """Build the stable wire response for either finding storage type."""
    finding_source, trigger_event_id = _finding_source_fields(finding)
    return ResolveFindingResponse(
        id=finding_id,
        finding_id=finding_id,
        finding_source=finding_source,
        trigger_event_id=uuid.UUID(trigger_event_id) if trigger_event_id else None,
        check_id=check_id,
        resolution=finding.resolution,
        resolution_reason=finding.resolution_reason,
        resolved_at=finding.resolved_at.isoformat() if finding.resolved_at else None,
        resolved_by=finding.resolved_by,
    )


# ---------------------------------------------------------------------------
# POST /api/v1/checks/findings/{finding_id}/resolve
# ---------------------------------------------------------------------------


@router.get(
    "/checks/findings/{finding_id}",
    status_code=status.HTTP_200_OK,
    responses={
        404: {"description": _MSG_FINDING_NOT_FOUND},
        500: {"description": "Internal Server Error"},
        501: {"description": "Not Implemented"},
        503: {"description": "Service Unavailable"},
    },
)
@handle_db_errors(_CODE_CHECKS_RESOLVE_FINDING)
async def get_finding(
    finding_id: uuid.UUID,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_CHECK_LIST),
) -> dict[str, Any]:
    """Read a check result or runless trigger-event guardrail finding."""
    async with session.begin():
        await set_rls_org(session, principal.organisation_id)
        await set_rls_user_context(session, principal.account_id, principal.org_role)

        check_res = (
            await session.execute(
                select(CheckResult).where(
                    CheckResult.id == finding_id,
                    CheckResult.organisation_id == principal.organisation_id,
                )
            )
        ).scalar_one_or_none()
        if check_res is not None:
            return {
                "id": str(check_res.id),
                "finding_id": str(check_res.id),
                "finding_type": "check_result",
                "check_id": str(check_res.check_id),
                "resolution": check_res.resolution,
                "resolution_reason": check_res.resolution_reason,
                "resolved_at": check_res.resolved_at.isoformat() if check_res.resolved_at else None,
                "resolved_by": str(check_res.resolved_by) if check_res.resolved_by else None,
                "detail": check_res.detail,
                "passed": check_res.passed,
                "outcome": check_res.outcome,
            }

        te_finding = await load_trigger_event_finding(
            session,
            str(finding_id),
            str(principal.organisation_id),
        )
        if te_finding is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_MSG_FINDING_NOT_FOUND)

        finding = te_finding
        return {
            "id": str(finding.id),
            "finding_id": str(finding.id),
            "finding_type": "trigger_event",
            "trigger_event_id": str(finding.trigger_event_id),
            "check_id": str(finding.check_id),
            "resolution": finding.resolution,
            "resolution_reason": finding.resolution_reason,
            "resolved_at": finding.resolved_at.isoformat() if finding.resolved_at else None,
            "resolved_by": str(finding.resolved_by) if finding.resolved_by else None,
            "detail": finding.detail,
            "passed": finding.passed,
            "outcome": finding.outcome,
        }


@router.post(
    "/checks/findings/{finding_id}/resolve",
    status_code=status.HTTP_200_OK,
    dependencies=[
        Depends(audited("api_access_post", "check_finding", principal_dep=get_current_tenant_user)),
    ],
    responses={
        400: {"description": "Invalid resolution value, or missing resolution reason"},
        404: {"description": _MSG_FINDING_NOT_FOUND},
        500: {"description": "Internal Server Error"},
        501: {"description": "Not Implemented"},
        503: {"description": "Service Unavailable"},
    },
)
@handle_db_errors(_CODE_CHECKS_RESOLVE_FINDING)
async def resolve_finding(
    finding_id: uuid.UUID,
    req: ResolveFindingRequest,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_CHECKS_RESOLVE_FINDING),
) -> ResolveFindingResponse:
    """Resolve a check/guardrail finding.

    Marks a finding as accepted, dismissed, superseded, or pending. A
    resolution that OVERRIDES the computed finding (everything except the
    pending revert) requires a reason and is attributed to the authenticated
    caller; it is stored alongside the verdict, never over it. Triggers mute
    policy evaluation for the associated check/guardrail definition and records
    an explicit audit event.
    """
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            await set_rls_user_context(session, principal.account_id, principal.org_role)
            finding, check_id = await _resolve_finding_record(session, finding_id, req, principal)
            finding_source, trigger_event_id_val = _finding_source_fields(finding)
            await append_audit_event(
                session,
                org_id=principal.organisation_id,
                event_type="check_finding_resolved",
                actor_user_id=principal.account_id,
                resource_type="check_finding",
                resource_id=finding_id,
                payload_json={
                    "finding_id": str(finding_id),
                    "finding_source": finding_source,
                    "trigger_event_id": trigger_event_id_val,
                    "check_id": str(check_id),
                    "resolution": req.resolution,
                    "reason": req.reason,
                },
            )

            await apply_mute_policy(
                session,
                str(check_id),
                str(principal.organisation_id),
                muted_by=None,
                automatic=True,
            )

        return _finding_response(finding_id, finding, check_id)
    except FindingResolutionError as e:
        if str(e) == _MSG_FINDING_NOT_FOUND:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)) from e
    except HTTPException:
        raise
    except Exception:
        _log.exception("checks.resolve_finding_error", extra={"org_id": str(principal.organisation_id)})
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="An unexpected error occurred while resolving the finding.",
        ) from None


# ---------------------------------------------------------------------------
# GET /api/v1/checks/{check_id}/acceptance-rate
# ---------------------------------------------------------------------------


@router.get(
    "/checks/{check_id}/acceptance-rate",
    status_code=status.HTTP_200_OK,
    responses={
        404: {"description": "Check definition not found"},
        500: {"description": "Internal Server Error"},
        501: {"description": "Not Implemented"},
        503: {"description": "Service Unavailable"},
    },
)
@handle_db_errors(_CODE_CHECKS_GET_ACCEPTANCE_RATE)
async def get_acceptance_rate(
    check_id: uuid.UUID,
    window_days: int | None = Query(None, ge=1, le=365),
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_CHECKS_GET_ACCEPTANCE_RATE),
) -> AcceptanceRateResponse:
    """Get the acceptance rate for a check/guardrail definition.

    Returns the percentage of findings resolved as 'accepted' out of all
    findings with a non-pending resolution. Optional window_days parameter
    limits the calculation to a recent time window.
    """
    from farna.core.checks.finding_resolver import compute_acceptance_rate

    async with session.begin():
        await set_rls_org(session, principal.organisation_id)
        await set_rls_user_context(session, principal.account_id, principal.org_role)

        # Verify the check definition exists
        check_def = await session.get(Check, check_id)
        if check_def is None or check_def.organisation_id != principal.organisation_id:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_MSG_CHECK_DEFINITION_NOT_FOUND)

        acceptance_rate, total_resolved = await compute_acceptance_rate(
            session,
            str(check_id),
            str(principal.organisation_id),
            window_days,
        )

    return AcceptanceRateResponse(
        check_id=check_id,
        acceptance_rate=acceptance_rate,
        total_resolved=total_resolved,
        window_days=window_days,
    )


# ---------------------------------------------------------------------------
# GET /api/v1/checks/{check_id}/mute-policy
# ---------------------------------------------------------------------------


@router.get(
    "/checks/{check_id}/mute-policy",
    status_code=status.HTTP_200_OK,
    responses={
        404: {"description": "Check definition not found"},
        500: {"description": "Internal Server Error"},
        501: {"description": "Not Implemented"},
        503: {"description": "Service Unavailable"},
    },
)
@handle_db_errors(_CODE_CHECKS_MUTE_POLICY)
async def get_mute_policy(
    check_id: uuid.UUID,
    window_days: int | None = Query(None, ge=1, le=365),
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_CHECKS_MUTE_POLICY),
) -> MutePolicyEvaluationResponse:
    """Get the mute policy evaluation for a check/guardrail definition.

    Returns whether the definition should be muted based on its acceptance
    rate and configured threshold, along with the current mute status.
    """
    from farna.core.checks.finding_resolver import evaluate_mute_policy

    async with session.begin():
        await set_rls_org(session, principal.organisation_id)
        await set_rls_user_context(session, principal.account_id, principal.org_role)

        # Verify the check definition exists
        check_def = await session.get(Check, check_id)
        if check_def is None or check_def.organisation_id != principal.organisation_id:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_MSG_CHECK_DEFINITION_NOT_FOUND)

        mute_check = await evaluate_mute_policy(
            session,
            str(check_id),
            str(principal.organisation_id),
            window_days,
        )

    return MutePolicyEvaluationResponse(
        check_id=check_id,
        should_mute=mute_check["should_mute"],
        acceptance_rate=mute_check["acceptance_rate"],
        total_outcomes=mute_check["total_outcomes"],
        threshold=mute_check["threshold"],
        min_outcomes=mute_check["min_outcomes"],
        reason=mute_check["reason"],
        is_muted=check_def.is_muted,
    )


# ---------------------------------------------------------------------------
# PATCH /api/v1/checks/{check_id}/mute-policy
# ---------------------------------------------------------------------------


@router.patch(
    "/checks/{check_id}/mute-policy",
    status_code=status.HTTP_200_OK,
    dependencies=[
        Depends(audited("check_mute_policy_updated", "check_definition", principal_dep=get_current_tenant_user)),
    ],
    responses={
        404: {"description": "Check definition not found"},
        500: {"description": "Internal Server Error"},
        501: {"description": "Not Implemented"},
        503: {"description": "Service Unavailable"},
    },
)
@handle_db_errors(_CODE_CHECKS_MUTE_POLICY)
async def update_mute_policy(
    check_id: uuid.UUID,
    req: MutePolicyConfigRequest,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_CHECKS_MUTE_POLICY),
) -> MutePolicyConfigResponse:
    """Update the mute policy configuration for a check/guardrail definition.

    Sets the acceptance rate threshold and minimum outcomes required before
    auto-mute is evaluated. Setting either to null disables auto-mute.
    """
    from farna.core.checks.finding_resolver import apply_mute_policy
    from farna.core.checks.mute_policy import record_mute_audit_event

    async with session.begin():
        await set_rls_org(session, principal.organisation_id)
        await set_rls_user_context(session, principal.account_id, principal.org_role)

        check_def = await session.get(Check, check_id)
        if check_def is None or check_def.organisation_id != principal.organisation_id:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_MSG_CHECK_DEFINITION_NOT_FOUND)

        # PATCH semantics: omitted fields retain their existing configuration.
        # Explicit null remains the documented way to clear one field and disable
        # auto-mute, so distinguish it from a field that was not sent.
        if "mute_threshold" in req.model_fields_set:
            check_def.mute_threshold = req.mute_threshold
        if "mute_min_outcomes" in req.model_fields_set:
            check_def.mute_min_outcomes = req.mute_min_outcomes

        # If unmuting by explicitly setting threshold/min_outcomes to null, also
        # clear mute status. An omitted field must not trigger this branch.
        if any(field in req.model_fields_set and getattr(req, field) is None for field in ("mute_threshold", "mute_min_outcomes")):
            check_def.is_muted = False
            check_def.muted_at = None
            check_def.muted_by = None

        # Re-evaluate mute policy if still configured. The automatic transition
        # path records a system-sourced audit event with the measured outcome.
        if check_def.mute_threshold is not None and check_def.mute_min_outcomes is not None:
            await apply_mute_policy(
                session,
                str(check_id),
                str(principal.organisation_id),
                muted_by=None,
                automatic=True,
            )

        await session.flush()

        # Record the user-authored policy mutation separately from any automatic
        # mute transition emitted by apply_mute_policy above.
        await record_mute_audit_event(
            session,
            str(check_id),
            str(principal.organisation_id),
            "policy_updated",
            acceptance_rate=check_def.acceptance_rate,
            threshold=check_def.mute_threshold,
            total_outcomes=None,
            actor_id=str(principal.account_id),
            actor_source="user",
            automatic=False,
        )

    return MutePolicyConfigResponse(
        check_id=check_id,
        is_muted=check_def.is_muted,
        mute_threshold=check_def.mute_threshold,
        mute_min_outcomes=check_def.mute_min_outcomes,
        acceptance_rate=check_def.acceptance_rate,
        muted_at=check_def.muted_at.isoformat() if check_def.muted_at else None,
        muted_by=check_def.muted_by,
    )


# ---------------------------------------------------------------------------
# POST /api/v1/checks/{check_id}/mute-policy/unmute
# ---------------------------------------------------------------------------


@router.post(
    "/checks/{check_id}/mute-policy/unmute",
    status_code=status.HTTP_200_OK,
    dependencies=[
        Depends(audited("check_mute_policy_unmuted", "check_definition", principal_dep=get_current_tenant_user)),
    ],
    responses={
        404: {"description": "Check definition not found"},
        500: {"description": "Internal Server Error"},
        501: {"description": "Not Implemented"},
        503: {"description": "Service Unavailable"},
    },
)
@handle_db_errors(_CODE_CHECKS_MUTE_POLICY)
async def unmute_definition_endpoint(
    check_id: uuid.UUID,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_CHECKS_MUTE_POLICY),
) -> MutePolicyConfigResponse:
    """Manually unmute a check/guardrail definition.

    Clears the mute status and recomputes the acceptance rate.
    """
    from farna.core.checks.finding_resolver import unmute_definition
    from farna.core.checks.mute_policy import record_mute_audit_event

    async with session.begin():
        await set_rls_org(session, principal.organisation_id)
        await set_rls_user_context(session, principal.account_id, principal.org_role)

        check_def = await session.get(Check, check_id)
        if check_def is None or check_def.organisation_id != principal.organisation_id:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_MSG_CHECK_DEFINITION_NOT_FOUND)

        if not check_def.is_muted:
            # Already unmuted, just return current state
            return MutePolicyConfigResponse(
                check_id=check_id,
                is_muted=check_def.is_muted,
                mute_threshold=check_def.mute_threshold,
                mute_min_outcomes=check_def.mute_min_outcomes,
                acceptance_rate=check_def.acceptance_rate,
                muted_at=check_def.muted_at.isoformat() if check_def.muted_at else None,
                muted_by=check_def.muted_by,
            )

        await unmute_definition(session, str(check_id), str(principal.organisation_id))

        # Record audit event
        await record_mute_audit_event(
            session,
            str(check_id),
            str(principal.organisation_id),
            "unmuted",
            acceptance_rate=check_def.acceptance_rate,
            threshold=check_def.mute_threshold,
            actor_id=str(principal.account_id),
        )

    return MutePolicyConfigResponse(
        check_id=check_id,
        is_muted=check_def.is_muted,
        mute_threshold=check_def.mute_threshold,
        mute_min_outcomes=check_def.mute_min_outcomes,
        acceptance_rate=check_def.acceptance_rate,
        muted_at=check_def.muted_at.isoformat() if check_def.muted_at else None,
        muted_by=check_def.muted_by,
    )


# ---------------------------------------------------------------------------
# POST /api/v1/checks/compare
# ---------------------------------------------------------------------------


# FAR-1472 exemption (read-only POST): compares two runs' stored check results
# side by side and writes nothing. Deliberately left in
# audit_coverage_baseline.txt.
@router.post(
    "/checks/compare",
    status_code=status.HTTP_200_OK,
    responses={
        404: {"description": "Not Found"},
        409: {"description": "Conflict"},
        500: {"description": "Internal Server Error"},
        501: {"description": "Not Implemented"},
        503: {"description": "Service Unavailable"},
    },
)
@handle_db_errors(_CODE_CHECKS_COMPARE_CHECKS)
async def compare_checks(
    req: CompareChecksRequest,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_CHECK_LIST),
) -> dict[str, Any]:
    """Compare check results between two runs side by side."""
    run_a, run_b, results_a, results_b = await _fetch_compare_checks(req, session, principal)

    check_ids = {r.check_id for r in results_a} | {r.check_id for r in results_b}
    check_defs = {}
    if check_ids:
        check_defs = await _fetch_check_definitions(check_ids, session, principal)

    results_by_check_a: dict[uuid.UUID, Any] = {r.check_id: r for r in results_a}
    results_by_check_b: dict[uuid.UUID, Any] = {r.check_id: r for r in results_b}

    compared: list[dict[str, Any]] = []
    for eid in sorted(check_ids):
        ra = results_by_check_a.get(eid)
        rb = results_by_check_b.get(eid)
        edef = check_defs.get(eid)
        result_a = _compare_result_payload(ra)
        result_b = _compare_result_payload(rb)
        compared.append(
            {
                "check_id": str(eid),
                "check_name": edef.name if edef else "unknown",
                "node_id": _compare_node_id(ra, rb),
                "result_a": result_a,
                "result_b": result_b,
                "delta": round(_compare_score(result_a) - _compare_score(result_b), 4),
            }
        )

    return {
        "run_a": {
            "id": str(run_a.id),
            "created_at": _iso_or_none(run_a.created_at),
            "variant_name": "A",
        },
        "run_b": {
            "id": str(run_b.id),
            "created_at": _iso_or_none(run_b.created_at),
            "variant_name": "B",
        },
        "results": compared,
    }


async def _fetch_compare_checks(
    req: "CompareChecksRequest",
    session: AsyncSession,
    principal: TenantPrincipal,
) -> tuple[Any, Any, Any, Any]:
    """Load both comparison runs plus their non-guardrail check results."""
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            await set_rls_user_context(session, principal.account_id, principal.org_role)

            run_a = (
                await session.execute(
                    select(Run).where(
                        Run.id == req.run_id_a,
                        Run.organisation_id == principal.organisation_id,
                    )
                )
            ).scalar_one_or_none()
            if run_a is None:
                raise HTTPException(status_code=404, detail="Run A not found")

            run_b = (
                await session.execute(
                    select(Run).where(
                        Run.id == req.run_id_b,
                        Run.organisation_id == principal.organisation_id,
                    )
                )
            ).scalar_one_or_none()
            if run_b is None:
                raise HTTPException(status_code=404, detail="Run B not found")

            # ADR 070 §4: comparing another team's runs is reading their check
            # results. Both runs must be inside the caller's team boundary —
            # the same shared predicate the run-detail family uses — and a
            # refusal is NOT FOUND so the comparison never confirms a foreign
            # run exists.
            if not await run_visible_to_principal(session, principal, run_a):
                raise HTTPException(status_code=404, detail="Run A not found")
            if not await run_visible_to_principal(session, principal, run_b):
                raise HTTPException(status_code=404, detail="Run B not found")

            results_a = (
                (
                    await session.execute(
                        select(CheckResult).where(
                            CheckResult.run_id == req.run_id_a,
                            CheckResult.organisation_id == principal.organisation_id,
                            non_guardrail_check_results_clause(),
                        )
                    )
                )
                .scalars()
                .all()
            )

            results_b = (
                (
                    await session.execute(
                        select(CheckResult).where(
                            CheckResult.run_id == req.run_id_b,
                            CheckResult.organisation_id == principal.organisation_id,
                            non_guardrail_check_results_clause(),
                        )
                    )
                )
                .scalars()
                .all()
            )
            return run_a, run_b, results_a, results_b
    except HTTPException:
        raise
    except IntegrityError:
        _log.exception(_CODE_CHECKS_COMPARE_CHECKS)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=MSG_RESOURCE_ALREADY_EXISTS,
        ) from None
    except ProgrammingError:
        _log.exception(_CODE_CHECKS_COMPARE_CHECKS)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_FEATURE_NOT_AVAILABLE,
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, "checks._fetch_compare_checks")
        _log.exception(_CODE_CHECKS_COMPARE_CHECKS)
        _log.warning("checks.compare_checks_first_block_db_error", extra={"org_id": str(principal.organisation_id)})
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=MSG_DB_OPERATION_FAILED,
        ) from None
    except Exception:
        _log.exception("checks.compare_checks_first_block_error", extra={"org_id": str(principal.organisation_id)})
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="An unexpected error occurred while comparing check results.",
        ) from None


async def _fetch_check_definitions(
    check_ids: set[uuid.UUID],
    session: AsyncSession,
    principal: TenantPrincipal,
) -> dict[uuid.UUID, Any]:
    """Load the check definitions referenced by the compared results."""
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            await set_rls_user_context(session, principal.account_id, principal.org_role)
            # FAR-1729: names come from the live ``checks`` table — reading the
            # frozen snapshot silently labels every post-cutover result
            # ``check_name: "unknown"`` in the compare payload.
            defs_rows = (
                (
                    await session.execute(
                        include_soft_deleted(
                            select(Check).where(
                                Check.id.in_(check_ids),
                                Check.organisation_id == principal.organisation_id,
                            )
                        )
                    )
                )
                .scalars()
                .all()
            )
            return {d.id: d for d in defs_rows}
    except HTTPException:
        raise
    except IntegrityError:
        _log.exception(_CODE_CHECKS_COMPARE_CHECKS)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=MSG_RESOURCE_ALREADY_EXISTS,
        ) from None
    except ProgrammingError:
        _log.exception(_CODE_CHECKS_COMPARE_CHECKS)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_FEATURE_NOT_AVAILABLE,
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, "checks._fetch_check_definitions")
        _log.exception(_CODE_CHECKS_COMPARE_CHECKS)
        _log.warning("checks.compare_checks_second_block_db_error", extra={"org_id": str(principal.organisation_id)})
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=MSG_DB_OPERATION_FAILED,
        ) from None
    except Exception:
        _log.exception("checks.compare_checks_second_block_error", extra={"org_id": str(principal.organisation_id)})
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="An unexpected error occurred while comparing check results.",
        ) from None


def _compare_result_payload(result: Any) -> dict[str, Any] | None:
    """Serialise one check result, or ``None`` when the run has no result for the check."""
    if result is None:
        return None
    return {
        "passed": result.passed,
        "score": result.score,
        "detail": result.detail,
    }


def _compare_score(result: dict[str, Any] | None) -> float:
    """Return the numeric score of a serialised check result, defaulting to zero."""
    if result is not None and result.get("score") is not None:
        return float(result["score"])
    return 0.0


def _compare_node_id(ra: Any, rb: Any) -> str | None:
    """Return the first available node id across the A/B results."""
    if ra is not None and ra.node_id:
        return str(ra.node_id)
    if rb is not None and rb.node_id:
        return str(rb.node_id)
    return None


def _iso_or_none(value: Any) -> str | None:
    """Return an ISO-formatted timestamp, or ``None`` when absent."""
    return value.isoformat() if value else None


# ---------------------------------------------------------------------------
# POST /api/v1/checks/from-run
# ---------------------------------------------------------------------------


async def _load_check_source_run(session: AsyncSession, principal: TenantPrincipal, run_id: uuid.UUID) -> Run:
    """Fetch the source run scoped to the caller's org AND team (404 otherwise)."""
    run = (
        await session.execute(
            select(Run).where(
                Run.id == run_id,
                Run.organisation_id == principal.organisation_id,
            )
        )
    ).scalar_one_or_none()
    if run is None:
        raise HTTPException(status_code=404, detail=MSG_RUN_NOT_FOUND)
    # ADR 070 §4: the same shared per-run clamp as the run-detail family. An
    # check definition may not be authored from a run outside the principal's
    # team boundary; a refusal is NOT FOUND so run existence is not confirmed.
    # The predicate is the leaf implementation, never a local team comparison.
    if not await run_visible_to_principal(session, principal, run):
        raise HTTPException(status_code=404, detail=MSG_RUN_NOT_FOUND)
    return run


async def _load_check_source_pipeline(session: AsyncSession, principal: TenantPrincipal, pipeline_id: Any) -> Pipeline:
    """Fetch the source run's pipeline scoped to the caller's org (404 when missing)."""
    pipeline = (
        await session.execute(
            select(Pipeline).where(
                Pipeline.id == pipeline_id,
                Pipeline.organisation_id == principal.organisation_id,
            )
        )
    ).scalar_one_or_none()
    if pipeline is None:
        raise HTTPException(status_code=404, detail=MSG_PIPELINE_NOT_FOUND)
    return pipeline


async def _load_node_sample_output(
    session: AsyncSession,
    principal: TenantPrincipal,
    run_id: uuid.UUID,
    node_id: uuid.UUID,
) -> dict[str, Any]:
    """Read the flagged node's output, wrapped as a dict sample for the check.

    FAR-583 read-switch: the blobs reassemble from run_node_outputs
    (new-table-only reader) inside the caller's transaction.
    """
    blobs = await read_run_blobs(session, run_id=run_id, organisation_id=principal.organisation_id)
    outputs = blobs.outputs or {}
    node_output = node_return(outputs, blobs.telemetry, str(node_id)) or node_return(outputs, blobs.telemetry, node_id.hex) or {}
    return node_output if isinstance(node_output, dict) else {"output": str(node_output)}


async def _check_from_run_source(
    session: AsyncSession,
    principal: TenantPrincipal,
    req: CreateCheckFromRunRequest,
) -> tuple[Run, dict[str, Any]]:
    """Load the from-run check source (run, pipeline, node output) in one transaction."""
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            await set_rls_user_context(session, principal.account_id, principal.org_role)
            run = await _load_check_source_run(session, principal, req.run_id)
            await _load_check_source_pipeline(session, principal, run.pipeline_id)
            sample_output = await _load_node_sample_output(session, principal, req.run_id, req.node_id)
            return run, sample_output
    except HTTPException:
        raise
    except IntegrityError:
        _log.exception(_CODE_CHECKS_CREATE_CHECK_RUN)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=MSG_RESOURCE_ALREADY_EXISTS,
        ) from None
    except ProgrammingError:
        _log.exception(_CODE_CHECKS_CREATE_CHECK_RUN)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_FEATURE_NOT_AVAILABLE,
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, "checks._check_from_run_source")
        _log.exception(_CODE_CHECKS_CREATE_CHECK_RUN)
        _log.warning("checks.create_check_from_run_first_block_db_error", extra={"org_id": str(principal.organisation_id)})
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=MSG_DB_OPERATION_FAILED,
        ) from None
    except Exception:
        _log.exception("checks.create_check_from_run_first_block_error", extra={"org_id": str(principal.organisation_id)})
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="An unexpected error occurred while creating a check from run output.",
        ) from None


def _build_check_config_json(check_type: str, sample_output: dict[str, Any]) -> dict[str, Any]:
    """Build the check definition's stub config from the sample output's first field."""
    field = next(iter(sample_output.keys())) if sample_output else ""
    if check_type == "regex":
        return {"field": field, "pattern": ""}
    if check_type == "json_schema":
        return {"field": field, "schema": {}}
    if check_type == "model_judge":
        # ADR 066 D8: new definitions must carry the typed dialect. This is the
        # "create check from run" stub, so it is a minimal one-question set the
        # author then edits (the full builder lands in S2).
        from farna.core.check_engine.typed_judge import TYPED_ANSWER_CONTRACT

        return {
            "field": field,
            "answer_contract": TYPED_ANSWER_CONTRACT,
            "backing": {"kind": "model_backend"},
            "questions": [
                {
                    "id": "verdict",
                    "type": "noul",
                    "instructions": "",
                    "criteria": [],
                    "weight": 1.0,
                    "required": True,
                    "min_pass_confidence": 0.5,
                }
            ],
            "pass_rule": {"kind": "weighted_score_at_least", "threshold": 0.5},
            "verdict_kind": "assessment",
        }
    if check_type == "custom_function":
        return {"field": field, "function": ""}
    return {}


async def _insert_check_definition(
    session: AsyncSession,
    principal: TenantPrincipal,
    req: CreateCheckFromRunRequest,
    run: Run,
    config_json: dict[str, Any],
) -> dict[str, Any]:
    """Persist the new check definition in its own transaction.

    Redirected to write to Check+PolicyGate via the shared helper (FAR-1101 chunk 3b).
    ``failure_behaviour`` is hardcoded to the ``"warn"`` default on this path,
    so callers never set it directly.  Returns a response dict for the caller.
    """
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            await set_rls_user_context(session, principal.account_id, principal.org_role)
            if req.node_id is not None:
                _require_gate_action_permission(principal, permission=_PERMISSION_GATE_CREATE)

            try:
                check_row = await create_or_update_check(
                    session,
                    org_id=principal.organisation_id,
                    account_id=principal.account_id,
                    pipeline_id=run.pipeline_id,
                    node_id=req.node_id,
                    name=req.name,
                    check_type=req.check_type,
                    config_json=config_json,
                    failure_behaviour="warn",
                    pass_threshold=None,
                    suite_id=None,
                    write_options=CheckWriteOptions(
                        # FAR-939 chunk 12: fresh create from a run sample —
                        # automatic (current behaviour).
                        evaluation_mode="automatic",
                    ),
                )
            except PolicyGateBindingViolationError as exc:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"PolicyGate binding violation: {exc}",
                ) from exc
            # Build a legacy-compatible dict for the caller
            return _check_def_to_dict(check_row)
    except HTTPException:
        raise
    except IntegrityError:
        _log.exception(_CODE_CHECKS_CREATE_CHECK_RUN)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Check definition references a resource that does not exist.",
        ) from None
    except ProgrammingError:
        _log.exception(_CODE_CHECKS_CREATE_CHECK_RUN)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_FEATURE_NOT_AVAILABLE,
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, "checks._insert_check_definition")
        _log.exception(_CODE_CHECKS_CREATE_CHECK_RUN)
        _log.warning("checks.create_check_from_run_second_block_db_error", extra={"org_id": str(principal.organisation_id)})
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=MSG_DB_OPERATION_FAILED,
        ) from None
    except Exception:
        _log.exception("checks.create_check_from_run_second_block_error", extra={"org_id": str(principal.organisation_id)})
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="An unexpected error occurred while creating a check from run output.",
        ) from None


@router.post(
    "/checks/from-run",
    status_code=status.HTTP_201_CREATED,
    dependencies=[
        Depends(audited("check_definition_created", "check_definition", principal_dep=get_current_tenant_user)),
        Depends(deny_break_glass_mint),
    ],
    responses={
        403: {"description": "Forbidden"},
        404: {"description": "Not Found"},
        409: {"description": "Conflict"},
        500: {"description": "Internal Server Error"},
        501: {"description": "Not Implemented"},
        503: {"description": "Service Unavailable"},
    },
)
@handle_db_errors(_CODE_CHECKS_CREATE_CHECK_RUN)
async def create_check_from_run(
    req: CreateCheckFromRunRequest,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_CHECK_DEFINITION_CREATE),
) -> dict[str, Any]:
    """Create a check definition pre-populated from run output. Operator or admin (FAR-735)."""
    _assert_check_definition_write_role(principal, "create")
    run, sample_output = await _check_from_run_source(session, principal, req)
    config_json = _build_check_config_json(req.check_type, sample_output)
    check_dict = await _insert_check_definition(session, principal, req, run, config_json)
    # check_dict is already a legacy-compatible dict from the redirect helper
    check_dict["sample_output"] = sample_output
    return check_dict
