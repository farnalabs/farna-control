"""Typed judge backend registry CRUD API (ADR 066 S3).

The registry holds two backing kinds only, enforced by DB CHECK constraints and
re-validated here with typed 422s:

* ``decision_model`` — vendor ``jev`` / model class ``system_one``, a vault
  credential reference (``secretref://<key>``; bare vault keys are canonicalised
  to that form) and optional ``base_url``. The resolved secret value is only
  ever read inside the probe and is never serialised in a response or audit.
* ``model_backend`` — a link to an existing org-owned ``model_backends`` row;
  credentials are reused, never duplicated here.

Activation runs a capability probe; a failed probe returns 422 and leaves the
stored status unchanged (a newly created row stays ``inactive``). ``DELETE`` is
a provenance-preserving disable (``status = 'inactive'``), not a hard delete.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal, NamedTuple

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from farna.api.db_error_handling import handle_db_errors
from farna.api.dependencies import get_db_session, require_org_feature_any_credential, require_permission, require_permission_any_credential
from farna.auth.dependencies import get_current_tenant_user
from farna.auth.jwt import TenantPrincipal
from farna.core.audit_coverage import audited
from farna.core.audit_logger import append_audit_event_isolated
from farna.core.check_engine.typed_judge_jev import JevProbeResult, probe_jev_backend
from farna.core.model_backend_endpoints import BaseUrlValidationError, validate_base_url
from farna.core.secrets_backend import (
    SECRET_REF_SCHEME,
    CredentialReferenceError,
    create_secrets_backend,
    parse_secret_ref,
    resolve_credential_reference,
)
from farna.db.models.model_backend import ModelBackend
from farna.db.models.typed_judge_backend import TypedJudgeBackend
from farna.db.rls import set_rls_org, set_rls_user_context
from farna.settings import Settings, get_settings

logger = logging.getLogger(__name__)

# ADR 066 D20: the judge backend registry is the hosted-egress selection
# surface, so every route requires the org-scoped typed_judge flag (default
# off). Read routes accept an `mk_` org API key through the any-credential
# permission gate, so the feature gate resolves the override for the same
# any-credential principal; write routes keep the JWT-only permission gate.
_REQUIRE_TYPED_JUDGE = require_org_feature_any_credential("typed_judge")

router = APIRouter(prefix="/api/v1/judge-backends", tags=["judge-backends"], dependencies=[_REQUIRE_TYPED_JUDGE])

_PERM_READ = "judge.backend.read"
_PERM_MANAGE = "judge.backend.manage"
_MSG_NOT_FOUND = "Judge backend not found"
_CODE_AUDIT_APPEND_FAILED = "judge_backends.audit_append_failed"
_CODE_LIST = "judge_backends.list"
_CODE_CREATE = "judge_backends.create"
_CODE_GET = "judge_backends.get"
_CODE_UPDATE = "judge_backends.update"
_CODE_DELETE = "judge_backends.delete"
_CODE_PROBE = "judge_backends.probe"
_CODE_ACTIVATE = "judge_backends.activate"

_VENDOR_JEV = "jev"
_MODEL_CLASS_DECISION = "system_one"
_ONE_ACTIVE_DECISION_MODEL_INDEX = "uq_typed_judge_backends_one_active_decision_model"


class JudgeBackendCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=1, max_length=255)
    kind: Literal["decision_model", "model_backend"]
    vendor: str | None = Field(default=None, max_length=50)
    model_class: str | None = Field(default=None, max_length=50)
    model_backend_id: uuid.UUID | None = None
    credential_secret_key: str | None = Field(default=None, max_length=255)
    base_url: str | None = Field(default=None, max_length=500)
    cost_per_call_usd: Decimal | None = Field(default=None, ge=0)
    status: Literal["active", "inactive"] = "inactive"


class JudgeBackendUpdate(BaseModel):
    """Mutable fields only; kind/vendor/model_class are rejected as extra fields."""

    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=255)
    credential_secret_key: str | None = Field(default=None, max_length=255)
    base_url: str | None = Field(default=None, max_length=500)
    cost_per_call_usd: Decimal | None = Field(default=None, ge=0)
    status: Literal["active", "inactive"] | None = None
    model_backend_id: uuid.UUID | None = None


class JudgeBackendResponse(BaseModel):
    id: uuid.UUID
    name: str
    kind: str
    vendor: str | None
    model_class: str | None
    model_backend_id: uuid.UUID | None
    credential_secret_key: str | None
    base_url: str | None
    cost_per_call_usd: float | None
    status: str
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class JudgeBackendListResponse(BaseModel):
    items: list[JudgeBackendResponse]
    total: int


class JudgeBackendProbeResponse(BaseModel):
    ok: bool
    detail: str


def _validation_error(loc: str, msg: str, *, code: str | None = None) -> HTTPException:
    detail: dict[str, Any] = {
        "type": "value_error",
        "loc": ["body", loc],
        "msg": msg,
    }
    if code is not None:
        detail["code"] = code
    return HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=[detail])


def _probe_failed(result: JevProbeResult, *, loc: str = "status") -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        detail=[
            {
                "type": "judge_backend_probe_failed",
                "loc": ["body", loc],
                "msg": result.detail or "judge backend capability probe failed",
            }
        ],
    )


def _normalise_name(raw: str) -> str:
    name = raw.strip()
    if not name:
        raise _validation_error("name", "name must not be blank")
    return name


def _normalise_base_url(value: str | None) -> str | None:
    """Validate a decision-model base URL; blank means the SDK default."""
    if value is None:
        return None
    stripped = value.strip()
    if not stripped:
        return None
    try:
        return validate_base_url(stripped)
    except BaseUrlValidationError as exc:
        raise _validation_error("base_url", str(exc), code=exc.code) from None


def _canonical_credential_reference(raw: str) -> str:
    """Validate and canonicalise a bare vault key or ``secretref://<key>``."""
    value = raw.strip()
    if not value:
        raise _validation_error("credential_secret_key", "credential_secret_key must not be blank", code="credential_reference_error")
    try:
        if value.startswith(SECRET_REF_SCHEME):
            key = parse_secret_ref(value)
        else:
            if any(ch.isspace() for ch in value):
                raise CredentialReferenceError(value, "vault key must not contain whitespace")
            key = value
    except CredentialReferenceError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=exc.validation_detail(["body", "credential_secret_key"]),
        ) from None
    canonical = f"{SECRET_REF_SCHEME}{key}"
    if len(canonical) > 255:
        raise _validation_error("credential_secret_key", "credential reference is too long", code="credential_reference_error")
    return canonical


def _to_response(row: TypedJudgeBackend) -> JudgeBackendResponse:
    cost = float(row.cost_per_call_usd) if row.cost_per_call_usd is not None else None
    return JudgeBackendResponse(
        id=row.id,
        name=row.name,
        kind=row.kind,
        vendor=row.vendor,
        model_class=row.model_class,
        model_backend_id=row.model_backend_id,
        credential_secret_key=row.credential_secret_key,
        base_url=row.base_url,
        cost_per_call_usd=cost,
        status=row.status,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _row_audit_payload(row: TypedJudgeBackend) -> dict[str, Any]:
    """Safe audit payload: reference only, never a resolved secret value."""
    return {
        "name": row.name,
        "kind": row.kind,
        "vendor": row.vendor,
        "model_class": row.model_class,
        "model_backend_id": str(row.model_backend_id) if row.model_backend_id is not None else None,
        "credential_secret_key": row.credential_secret_key,
        "base_url": row.base_url,
        "cost_per_call_usd": str(row.cost_per_call_usd) if row.cost_per_call_usd is not None else None,
        "status": row.status,
    }


def _serialise_updates(updates: dict[str, Any]) -> dict[str, Any]:
    """JSON-safe audit copy of an update dict (no secret values live here)."""
    safe: dict[str, Any] = {}
    for key, value in updates.items():
        if isinstance(value, uuid.UUID | Decimal):
            safe[key] = str(value)
        else:
            safe[key] = value
    return safe


async def _emit_audit(
    session: AsyncSession,
    principal: TenantPrincipal,
    *,
    event_type: str,
    backend_id: uuid.UUID,
    payload: dict[str, Any],
) -> None:
    await append_audit_event_isolated(
        session,
        principal,
        resource_type="judge_backend",
        resource_id=backend_id,
        event_type=event_type,
        payload=payload,
        log_key=_CODE_AUDIT_APPEND_FAILED,
    )


async def _rls_enter(session: AsyncSession, principal: TenantPrincipal) -> None:
    await set_rls_org(session, principal.organisation_id)
    await set_rls_user_context(session, principal.account_id, principal.org_role)


async def _load_row(session: AsyncSession, org_id: uuid.UUID, backend_id: uuid.UUID) -> TypedJudgeBackend | None:
    stmt = select(TypedJudgeBackend).where(
        TypedJudgeBackend.id == backend_id,
        TypedJudgeBackend.organisation_id == org_id,
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def _name_taken(
    session: AsyncSession,
    org_id: uuid.UUID,
    name: str,
    *,
    exclude_id: uuid.UUID | None = None,
) -> bool:
    stmt = select(TypedJudgeBackend.id).where(
        TypedJudgeBackend.organisation_id == org_id,
        TypedJudgeBackend.name == name,
    )
    if exclude_id is not None:
        stmt = stmt.where(TypedJudgeBackend.id != exclude_id)
    return (await session.execute(stmt)).scalar_one_or_none() is not None


async def _linked_model_backend_exists(
    session: AsyncSession,
    org_id: uuid.UUID,
    model_backend_id: uuid.UUID,
) -> bool:
    stmt = select(ModelBackend.id).where(
        ModelBackend.id == model_backend_id,
        ModelBackend.organisation_id == org_id,
    )
    return (await session.execute(stmt)).scalar_one_or_none() is not None


def _single_active_decision_model_conflict(
    *,
    vendor: str | None,
    model_class: str | None,
    existing: TypedJudgeBackend | None = None,
) -> HTTPException:
    """Build the typed 409 for a second active decision-model row."""
    if existing is not None:
        detail = f"An active decision_model judge backend for vendor {vendor!r} and model class {model_class!r} already exists (id {existing.id}, name {existing.name!r}); only one active decision_model judge backend is allowed per organisation/vendor/model_class"
    else:
        detail = f"An active decision_model judge backend for vendor {vendor!r} and model class {model_class!r} already exists; only one active decision_model judge backend is allowed per organisation/vendor/model_class"
    return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=detail)


def _is_one_active_decision_model_conflict(exc: IntegrityError) -> bool:
    """Whether an ``IntegrityError`` came from the one-active decision-model index.

    PostgreSQL names the violated index in the error; the SQLite test schema
    reports the indexed column tuple instead, so accept either shape.
    """
    message = str(exc)
    if _ONE_ACTIVE_DECISION_MODEL_INDEX in message:
        return True
    return "typed_judge_backends.organisation_id" in message and "typed_judge_backends.vendor" in message and "typed_judge_backends.model_class" in message


async def _ensure_single_active_decision_model(
    session: AsyncSession,
    principal: TenantPrincipal,
    backend_id: uuid.UUID,
) -> None:
    """Reject activating a second active decision-model row with a typed 409.

    This is the friendly sequential check ahead of the probe. The partial
    unique index is the concurrency backstop (translated in the persist paths).
    """
    async with session.begin():
        await _rls_enter(session, principal)
        target = await _load_row(session, principal.organisation_id, backend_id)
        if target is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_MSG_NOT_FOUND)
        if target.kind != "decision_model":
            return
        stmt = select(TypedJudgeBackend).where(
            TypedJudgeBackend.organisation_id == principal.organisation_id,
            TypedJudgeBackend.kind == "decision_model",
            TypedJudgeBackend.status == "active",
            TypedJudgeBackend.vendor == target.vendor,
            TypedJudgeBackend.model_class == target.model_class,
            TypedJudgeBackend.id != target.id,
        )
        existing = (await session.execute(stmt)).scalars().first()
        if existing is not None:
            raise _single_active_decision_model_conflict(
                vendor=target.vendor,
                model_class=target.model_class,
                existing=existing,
            )


class _CreateFields(NamedTuple):
    vendor: str | None
    model_class: str | None
    credential_ref: str | None
    model_backend_id: uuid.UUID | None


def _resolve_decision_model_create(req: JudgeBackendCreate) -> _CreateFields:
    vendor = req.vendor if req.vendor is not None else _VENDOR_JEV
    model_class = req.model_class if req.model_class is not None else _MODEL_CLASS_DECISION
    if vendor != _VENDOR_JEV:
        raise _validation_error("vendor", f"decision_model vendor must be {_VENDOR_JEV!r}")
    if model_class != _MODEL_CLASS_DECISION:
        raise _validation_error("model_class", f"decision_model model_class must be {_MODEL_CLASS_DECISION!r}")
    if req.model_backend_id is not None:
        raise _validation_error("model_backend_id", "model_backend_id must be absent for a decision_model judge")
    if req.credential_secret_key is None:
        raise _validation_error("credential_secret_key", "credential_secret_key is required for a decision_model judge")
    credential_ref = _canonical_credential_reference(req.credential_secret_key)
    return _CreateFields(
        vendor=vendor,
        model_class=model_class,
        credential_ref=credential_ref,
        model_backend_id=None,
    )


def _resolve_model_backend_create(req: JudgeBackendCreate) -> _CreateFields:
    if req.vendor is not None:
        raise _validation_error("vendor", "vendor must be absent for a model_backend judge")
    if req.model_class is not None:
        raise _validation_error("model_class", "model_class must be absent for a model_backend judge")
    if req.credential_secret_key is not None:
        raise _validation_error("credential_secret_key", "credential_secret_key must be absent for a model_backend judge")
    if req.base_url is not None:
        raise _validation_error("base_url", "base_url is not allowed for a model_backend judge")
    if req.model_backend_id is None:
        raise _validation_error("model_backend_id", "model_backend_id is required for a model_backend judge")
    return _CreateFields(
        vendor=None,
        model_class=None,
        credential_ref=None,
        model_backend_id=req.model_backend_id,
    )


def _resolve_create_fields(req: JudgeBackendCreate) -> _CreateFields:
    if req.kind == "decision_model":
        return _resolve_decision_model_create(req)
    return _resolve_model_backend_create(req)


async def _persist_created_backend(
    session: AsyncSession,
    principal: TenantPrincipal,
    req: JudgeBackendCreate,
    *,
    name: str,
    base_url: str | None,
    resolved: _CreateFields,
) -> uuid.UUID:
    async with session.begin():
        await _rls_enter(session, principal)
        if resolved.model_backend_id is not None and not await _linked_model_backend_exists(
            session,
            principal.organisation_id,
            resolved.model_backend_id,
        ):
            raise _validation_error("model_backend_id", "model backend was not found in this organisation")
        if await _name_taken(session, principal.organisation_id, name):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"A judge backend with name {name!r} already exists in this organisation",
            )
        row = TypedJudgeBackend(
            organisation_id=principal.organisation_id,
            name=name,
            kind=req.kind,
            vendor=resolved.vendor,
            model_class=resolved.model_class,
            model_backend_id=resolved.model_backend_id,
            credential_secret_key=resolved.credential_ref,
            base_url=base_url,
            cost_per_call_usd=req.cost_per_call_usd,
            status="inactive",
        )
        session.add(row)
        await session.flush()
        row_id = row.id
        created_payload = _row_audit_payload(row)
    await _emit_audit(
        session,
        principal,
        event_type="judge_backend_created",
        backend_id=row_id,
        payload=created_payload,
    )
    return row_id


async def _probe_and_activate(
    session: AsyncSession,
    settings: Settings,
    principal: TenantPrincipal,
    backend_id: uuid.UUID,
    *,
    kind: str,
    model_backend_id: uuid.UUID | None,
    credential_secret_key: str | None,
    base_url: str | None,
) -> None:
    await _ensure_single_active_decision_model(session, principal, backend_id)
    result = await _probe_backend(
        session,
        settings,
        principal,
        kind=kind,
        model_backend_id=model_backend_id,
        credential_secret_key=credential_secret_key,
        base_url=base_url,
    )
    if not result.ok:
        raise _probe_failed(result)
    conflict_vendor: str | None = None
    conflict_model_class: str | None = None
    try:
        async with session.begin():
            await _rls_enter(session, principal)
            active_row = await _load_row(session, principal.organisation_id, backend_id)
            if active_row is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_MSG_NOT_FOUND)
            conflict_vendor = active_row.vendor
            conflict_model_class = active_row.model_class
            active_row.status = "active"
    except IntegrityError as exc:
        if not _is_one_active_decision_model_conflict(exc):
            raise
        raise _single_active_decision_model_conflict(
            vendor=conflict_vendor,
            model_class=conflict_model_class,
        ) from None
    await _emit_audit(
        session,
        principal,
        event_type="judge_backend_updated",
        backend_id=backend_id,
        payload={
            "backend_id": str(backend_id),
            "status": "active",
            "changed_fields": {"status": "active"},
        },
    )


async def _probe_decision_model(
    session: AsyncSession,
    settings: Settings,
    principal: TenantPrincipal,
    credential_secret_key: str | None,
    base_url: str | None,
) -> JevProbeResult:
    """Resolve the vault reference under RLS, then probe Jev outside the tx."""
    api_key: str | None = None
    reference_error = "credential reference resolved to an empty value"
    if not credential_secret_key:
        return JevProbeResult(ok=False, detail="decision_model judge has no credential reference")
    try:
        async with session.begin():
            await _rls_enter(session, principal)
            secrets_backend = create_secrets_backend(fernet_key=settings.fernet_key, session=session)
            api_key = await resolve_credential_reference(secrets_backend, credential_secret_key)
    except CredentialReferenceError as exc:
        reference_error = f"vault key {exc.key!r}: {exc.reason}"
    except Exception as exc:
        logger.warning("judge_backends.credential_resolution_failed", extra={"exception_type": type(exc).__name__})
        return JevProbeResult(ok=False, detail=f"credential reference could not be resolved ({type(exc).__name__})")
    if api_key is None:
        return JevProbeResult(ok=False, detail=reference_error)
    return await probe_jev_backend(api_key=api_key, base_url=base_url)


async def _probe_model_backend(
    session: AsyncSession,
    principal: TenantPrincipal,
    model_backend_id: uuid.UUID | None,
) -> JevProbeResult:
    if model_backend_id is None:
        return JevProbeResult(ok=False, detail="model_backend judge has no linked model backend")
    async with session.begin():
        await _rls_enter(session, principal)
        linked = (
            await session.execute(
                select(ModelBackend).where(
                    ModelBackend.id == model_backend_id,
                    ModelBackend.organisation_id == principal.organisation_id,
                )
            )
        ).scalar_one_or_none()
        if linked is None:
            return JevProbeResult(ok=False, detail="linked model backend was not found in this organisation")
        if linked.status != "active":
            return JevProbeResult(ok=False, detail=f"linked model backend is not active (status {linked.status!r})")
        linked_name = linked.name
    return JevProbeResult(ok=True, detail=f"linked model backend {linked_name!r} is active")


async def _probe_backend(
    session: AsyncSession,
    settings: Settings,
    principal: TenantPrincipal,
    *,
    kind: str,
    model_backend_id: uuid.UUID | None,
    credential_secret_key: str | None,
    base_url: str | None,
) -> JevProbeResult:
    if kind == "decision_model":
        return await _probe_decision_model(session, settings, principal, credential_secret_key, base_url)
    if kind == "model_backend":
        return await _probe_model_backend(session, principal, model_backend_id)
    return JevProbeResult(ok=False, detail=f"unsupported judge backend kind {kind!r}")


async def _read_row_response(
    session: AsyncSession,
    principal: TenantPrincipal,
    backend_id: uuid.UUID,
) -> JudgeBackendResponse:
    async with session.begin():
        await _rls_enter(session, principal)
        row = await _load_row(session, principal.organisation_id, backend_id)
        if row is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_MSG_NOT_FOUND)
        return _to_response(row)


@router.get("", responses={401: {"description": "Unauthorized"}})
@handle_db_errors(_CODE_LIST)
async def list_judge_backends_endpoint(
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission_any_credential(_PERM_READ),
) -> JudgeBackendListResponse:
    """List the organisation's declared judge backends, ordered by name then id."""
    async with session.begin():
        await _rls_enter(session, principal)
        stmt = select(TypedJudgeBackend).where(TypedJudgeBackend.organisation_id == principal.organisation_id).order_by(TypedJudgeBackend.name.asc(), TypedJudgeBackend.id.asc())
        rows = list((await session.execute(stmt)).scalars())
        items = [_to_response(row) for row in rows]
    return JudgeBackendListResponse(items=items, total=len(items))


@router.get("/{backend_id}", responses={401: {"description": "Unauthorized"}})
@handle_db_errors(_CODE_GET)
async def get_judge_backend_endpoint(
    backend_id: uuid.UUID,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission_any_credential(_PERM_READ),
) -> JudgeBackendResponse:
    async with session.begin():
        await _rls_enter(session, principal)
        row = await _load_row(session, principal.organisation_id, backend_id)
        if row is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_MSG_NOT_FOUND)
        return _to_response(row)


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    responses={401: {"description": "Unauthorized"}},
    dependencies=[
        Depends(
            audited(
                "api_access_post",
                "judge_backend",
                principal_dep=get_current_tenant_user,
                success_event_inline=True,
            )
        )
    ],
)
@handle_db_errors(_CODE_CREATE)
async def create_judge_backend_endpoint(
    req: JudgeBackendCreate,
    session: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
    principal: TenantPrincipal = require_permission(_PERM_MANAGE),
) -> JudgeBackendResponse:
    """Create a judge backend (persisted inactive first; activation probes)."""
    name = _normalise_name(req.name)
    resolved = _resolve_create_fields(req)
    base_url = _normalise_base_url(req.base_url)
    row_id = await _persist_created_backend(
        session,
        principal,
        req,
        name=name,
        base_url=base_url,
        resolved=resolved,
    )

    if req.status == "active":
        await _probe_and_activate(
            session,
            settings,
            principal,
            row_id,
            kind=req.kind,
            model_backend_id=resolved.model_backend_id,
            credential_secret_key=resolved.credential_ref,
            base_url=base_url,
        )

    return await _read_row_response(session, principal, row_id)


@dataclass
class _UpdateDraft:
    org_id: uuid.UUID
    backend_id: uuid.UUID
    kind: str
    old_status: str
    new_name: str
    new_cred_ref: str | None
    new_base_url: str | None
    new_model_backend_id: uuid.UUID | None
    new_status: str
    updates: dict[str, Any] = field(default_factory=dict)


async def _apply_name_update(session: AsyncSession, draft: _UpdateDraft, raw_name: Any) -> None:
    if raw_name is None:
        raise _validation_error("name", "name must not be null")
    new_name = _normalise_name(str(raw_name))
    if new_name != draft.new_name and await _name_taken(
        session,
        draft.org_id,
        new_name,
        exclude_id=draft.backend_id,
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"A judge backend with name {new_name!r} already exists in this organisation",
        )
    draft.new_name = new_name
    draft.updates["name"] = new_name


def _apply_credential_update(draft: _UpdateDraft, raw_cred: Any) -> None:
    if draft.kind != "decision_model":
        raise _validation_error("credential_secret_key", "credential_secret_key is not allowed for a model_backend judge")
    if raw_cred is None:
        raise _validation_error("credential_secret_key", "credential_secret_key must not be null")
    credential_ref = _canonical_credential_reference(str(raw_cred))
    draft.new_cred_ref = credential_ref
    draft.updates["credential_secret_key"] = credential_ref


def _apply_base_url_update(draft: _UpdateDraft, raw_base_url: Any) -> None:
    if draft.kind != "decision_model":
        raise _validation_error("base_url", "base_url is not allowed for a model_backend judge")
    base_url = _normalise_base_url(raw_base_url)
    draft.new_base_url = base_url
    draft.updates["base_url"] = base_url


def _apply_cost_update(draft: _UpdateDraft, raw_cost: Any) -> None:
    cost = raw_cost if raw_cost is None else Decimal(str(raw_cost))
    draft.updates["cost_per_call_usd"] = cost


async def _apply_model_backend_update(session: AsyncSession, draft: _UpdateDraft, raw_mb: Any) -> None:
    if draft.kind != "model_backend":
        raise _validation_error("model_backend_id", "model_backend_id is not allowed for a decision_model judge")
    if raw_mb is None:
        raise _validation_error("model_backend_id", "model_backend_id must not be null")
    model_backend_id = uuid.UUID(str(raw_mb))
    if not await _linked_model_backend_exists(session, draft.org_id, model_backend_id):
        raise _validation_error("model_backend_id", "model backend was not found in this organisation")
    draft.new_model_backend_id = model_backend_id
    draft.updates["model_backend_id"] = model_backend_id


def _apply_status_update(draft: _UpdateDraft, raw_status: Any) -> None:
    if raw_status is None:
        raise _validation_error("status", "status must not be null")
    new_status = str(raw_status)
    draft.new_status = new_status
    draft.updates["status"] = new_status


async def _apply_update_fields(
    session: AsyncSession,
    draft: _UpdateDraft,
    fields: dict[str, Any],
) -> None:
    if "name" in fields:
        await _apply_name_update(session, draft, fields["name"])
    if "credential_secret_key" in fields:
        _apply_credential_update(draft, fields["credential_secret_key"])
    if "base_url" in fields:
        _apply_base_url_update(draft, fields["base_url"])
    if "cost_per_call_usd" in fields:
        _apply_cost_update(draft, fields["cost_per_call_usd"])
    if "model_backend_id" in fields:
        await _apply_model_backend_update(session, draft, fields["model_backend_id"])
    if "status" in fields:
        _apply_status_update(draft, fields["status"])


async def _prepare_update(
    session: AsyncSession,
    principal: TenantPrincipal,
    backend_id: uuid.UUID,
    fields: dict[str, Any],
) -> _UpdateDraft:
    async with session.begin():
        await _rls_enter(session, principal)
        existing = await _load_row(session, principal.organisation_id, backend_id)
        if existing is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_MSG_NOT_FOUND)
        draft = _UpdateDraft(
            org_id=principal.organisation_id,
            backend_id=backend_id,
            kind=existing.kind,
            old_status=existing.status,
            new_name=existing.name,
            new_cred_ref=existing.credential_secret_key,
            new_base_url=existing.base_url,
            new_model_backend_id=existing.model_backend_id,
            new_status=existing.status,
        )
        await _apply_update_fields(session, draft, fields)
    return draft


def _requires_probe(draft: _UpdateDraft, fields: dict[str, Any]) -> bool:
    activation_relevant = any(key in fields for key in ("credential_secret_key", "base_url", "model_backend_id"))
    return draft.new_status == "active" and ("status" in fields or activation_relevant)


async def _persist_update(
    session: AsyncSession,
    principal: TenantPrincipal,
    draft: _UpdateDraft,
) -> None:
    final_status = draft.old_status
    conflict_vendor: str | None = None
    conflict_model_class: str | None = None
    try:
        async with session.begin():
            await _rls_enter(session, principal)
            row = await _load_row(session, principal.organisation_id, draft.backend_id)
            if row is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_MSG_NOT_FOUND)
            conflict_vendor = row.vendor
            conflict_model_class = row.model_class
            for key, value in draft.updates.items():
                setattr(row, key, value)
            final_status = row.status
    except IntegrityError as exc:
        if not _is_one_active_decision_model_conflict(exc):
            raise
        raise _single_active_decision_model_conflict(
            vendor=conflict_vendor,
            model_class=conflict_model_class,
        ) from None
    safe_changes = _serialise_updates(draft.updates)
    event_type = "judge_backend_disabled" if draft.old_status == "active" and final_status == "inactive" else "judge_backend_updated"
    await _emit_audit(
        session,
        principal,
        event_type=event_type,
        backend_id=draft.backend_id,
        payload={
            "backend_id": str(draft.backend_id),
            "status": final_status,
            "changed_fields": safe_changes,
        },
    )


@router.patch(
    "/{backend_id}",
    responses={401: {"description": "Unauthorized"}},
    dependencies=[
        Depends(
            audited(
                "api_access_patch",
                "judge_backend",
                principal_dep=get_current_tenant_user,
                success_event_inline=True,
            )
        )
    ],
)
@handle_db_errors(_CODE_UPDATE)
async def update_judge_backend_endpoint(
    backend_id: uuid.UUID,
    req: JudgeBackendUpdate,
    session: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
    principal: TenantPrincipal = require_permission(_PERM_MANAGE),
) -> JudgeBackendResponse:
    """Update mutable fields; activation (effective status active) probes first.

    kind/vendor/model_class are immutable and rejected by the model's extra
    forbid. A failed probe leaves the stored row untouched.
    """
    fields: dict[str, Any] = req.model_dump(exclude_unset=True)
    draft = await _prepare_update(session, principal, backend_id, fields)
    if _requires_probe(draft, fields):
        if draft.kind == "decision_model" and draft.new_status == "active":
            await _ensure_single_active_decision_model(session, principal, backend_id)
        result = await _probe_backend(
            session,
            settings,
            principal,
            kind=draft.kind,
            model_backend_id=draft.new_model_backend_id,
            credential_secret_key=draft.new_cred_ref,
            base_url=draft.new_base_url,
        )
        if not result.ok:
            raise _probe_failed(result)
    if draft.updates:
        await _persist_update(session, principal, draft)
    return await _read_row_response(session, principal, backend_id)


@router.delete(
    "/{backend_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={401: {"description": "Unauthorized"}},
    dependencies=[
        Depends(
            audited(
                "api_access_delete",
                "judge_backend",
                principal_dep=get_current_tenant_user,
                success_event_inline=True,
            )
        )
    ],
)
@handle_db_errors(_CODE_DELETE)
async def delete_judge_backend_endpoint(
    backend_id: uuid.UUID,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_PERM_MANAGE),
) -> None:
    """Disable a judge backend (status inactive), preserving provenance."""
    async with session.begin():
        await _rls_enter(session, principal)
        row = await _load_row(session, principal.organisation_id, backend_id)
        if row is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_MSG_NOT_FOUND)
        previous_status = row.status
        row.status = "inactive"
    await _emit_audit(
        session,
        principal,
        event_type="judge_backend_disabled",
        backend_id=backend_id,
        payload={
            "backend_id": str(backend_id),
            "status": "inactive",
            "previous_status": previous_status,
        },
    )


@router.post(
    "/{backend_id}/probe",
    responses={401: {"description": "Unauthorized"}},
    dependencies=[
        Depends(
            audited(
                "judge_backend_probed",
                "judge_backend",
                principal_dep=get_current_tenant_user,
            )
        )
    ],
)
@handle_db_errors(_CODE_PROBE)
async def probe_judge_backend_endpoint(
    backend_id: uuid.UUID,
    session: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
    principal: TenantPrincipal = require_permission(_PERM_MANAGE),
) -> JudgeBackendProbeResponse:
    """Run the capability probe without changing the stored status."""
    async with session.begin():
        await _rls_enter(session, principal)
        row = await _load_row(session, principal.organisation_id, backend_id)
        if row is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_MSG_NOT_FOUND)
        kind = row.kind
        model_backend_id = row.model_backend_id
        credential_ref = row.credential_secret_key
        base_url = row.base_url
    result = await _probe_backend(
        session,
        settings,
        principal,
        kind=kind,
        model_backend_id=model_backend_id,
        credential_secret_key=credential_ref,
        base_url=base_url,
    )
    return JudgeBackendProbeResponse(ok=result.ok, detail=result.detail)


@router.post(
    "/{backend_id}/activate",
    responses={401: {"description": "Unauthorized"}},
    dependencies=[
        Depends(
            audited(
                "api_access_post",
                "judge_backend",
                principal_dep=get_current_tenant_user,
                success_event_inline=True,
            )
        )
    ],
)
@handle_db_errors(_CODE_ACTIVATE)
async def activate_judge_backend_endpoint(
    backend_id: uuid.UUID,
    session: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
    principal: TenantPrincipal = require_permission(_PERM_MANAGE),
) -> JudgeBackendResponse:
    """Probe the backend and activate it on success; failure returns 422."""
    async with session.begin():
        await _rls_enter(session, principal)
        row = await _load_row(session, principal.organisation_id, backend_id)
        if row is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_MSG_NOT_FOUND)
        kind = row.kind
        model_backend_id = row.model_backend_id
        credential_ref = row.credential_secret_key
        base_url = row.base_url
    await _probe_and_activate(
        session,
        settings,
        principal,
        backend_id,
        kind=kind,
        model_backend_id=model_backend_id,
        credential_secret_key=credential_ref,
        base_url=base_url,
    )
    return await _read_row_response(session, principal, backend_id)
