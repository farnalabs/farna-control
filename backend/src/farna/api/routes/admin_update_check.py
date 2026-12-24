"""Admin surface for the opt-in version-notification update check.

System-admin gated (``system.config.manage``, the same instance-wide config gate
the SystemConfig admin surface uses). Four operations:

* ``GET  /api/v1/admin/update-check``        — the status payload.
* ``PUT  /api/v1/admin/update-check/config`` — set automatic checks / feed URL / interval.
* ``POST /api/v1/admin/update-check/run``    — run one manual check now.
* ``POST /api/v1/admin/update-check/import`` — import a signed manifest (+ optional
  artifact files) for an air-gapped instance.

``FARNA_CONTROL_UPDATE_CHECK_EGRESS_ALLOWED`` is the hard egress ceiling: when
it is false no HTTP client is constructed on any path and stored config cannot
override it. ``POST /run`` therefore RAISES a 409 naming that setting rather
than returning a failure-shaped 200, and the ``audited(...)`` dependency records
the error outcome. The stored in-app toggle controls AUTOMATIC checks only; a
manual run is permitted whenever the ceiling allows egress.

The status payload NEVER implies "up to date" when egress is disallowed or no
verified result exists: ``state`` is ``disabled``/``unknown``,
``latest_version`` and ``update_available`` are null, and the message reads
"Update check disabled" or "no verified latest version". See
``docs/version-notification.md``.
"""

from __future__ import annotations

import json
import logging
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from farna.api.constants import PERM_SYSTEM_CONFIG_MANAGE
from farna.api.db_error_handling import handle_db_errors
from farna.api.dependencies import (
    get_db_session,
    require_permission_any_credential,
    require_system_permission,
    resolve_audit_principal,
)
from farna.auth.jwt import AuthenticatedPrincipal, TenantPrincipal
from farna.core.audit_coverage import audited
from farna.core.update_check.models import UpdateCheckConfig
from farna.core.update_check.service import (
    UpdateCheckEgressDisabledError,
    UpdateCheckService,
    UpdateCheckVerificationError,
)
from farna.core.update_check.store import SessionUpdateCheckStore
from farna.version import get_version

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/admin/update-check", tags=["admin-update-check"])

_UPDATE_CHECK_PERMISSION = PERM_SYSTEM_CONFIG_MANAGE
# The status READ uses the org-level configuration read key (viewer floor) so an
# ``mk_`` org API key can read it too; see ``get_update_check_status``.
_UPDATE_CHECK_READ_PERMISSION = "org.config"


class UpdateCheckEgressDisabledHTTPError(HTTPException):
    """409 raised when a manual check is refused by the egress ceiling.

    Subclassing ``HTTPException`` keeps the passthrough decorators
    (``handle_db_errors``) re-raising it unchanged, and raising (rather than
    returning a failure-shaped 200) makes the ``audited(...)`` dependency record
    ``outcome="error"``.
    """

    error_code = "update_check.egress_disabled"

    def __init__(self) -> None:
        super().__init__(
            status_code=status.HTTP_409_CONFLICT,
            detail=("update_check.egress_disabled: FARNA_CONTROL_UPDATE_CHECK_EGRESS_ALLOWED is false, so the update check is not permitted to make outbound requests"),
        )


class AdvisoryPayload(BaseModel):
    identifier: str
    severity: str
    fixed_in: str
    summary: str
    url: str
    affected: bool


class UpdateCheckStatusPayload(BaseModel):
    running_version: str
    egress_allowed: bool
    auto_check_enabled: bool
    feed_url: str
    interval_seconds: int
    last_check_at: str | None
    last_check_result: Literal["ok", "failed", "never"]
    last_check_error: str | None
    latest_version: str | None
    update_available: bool | None
    state: Literal["disabled", "unknown", "up_to_date", "update_available"]
    message: str
    channel: str | None = None
    minimum_upgrade_from: str | None = None
    release_date: str | None = None
    notes_url: str | None = None
    advisories: list[AdvisoryPayload] = Field(default_factory=list)


class UpdateCheckConfigPayload(BaseModel):
    auto_check_enabled: bool
    feed_url: str = ""
    interval_seconds: int = Field(default=86400, ge=3600)


def _validate_feed_url(feed_url: str) -> None:
    """Refuse a non-http(s), host-less, or userinfo feed URL when one is supplied."""
    if not feed_url:
        return
    parsed = urlsplit(feed_url)
    if parsed.scheme.lower() not in {"http", "https"}:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="feed_url must be an http or https URL")
    if not parsed.hostname:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="feed_url must include a hostname")
    if parsed.username is not None or parsed.password is not None:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="feed_url must not contain userinfo credentials")


@router.get("", responses={500: {"description": "Internal Server Error"}})
@handle_db_errors("admin.update_check.get_status")
async def get_update_check_status(
    session: Annotated[AsyncSession, Depends(get_db_session)],
    # The status READ is gated by the org-level configuration read key
    # (``org.config``, viewer floor) via the any-credential variant, mirroring
    # the sibling instance-level admin read ``GET /api/v1/admin/air-gap/readiness``
    # for consistency. The read-credential ratchet's documented preference for a NEW
    # non-``mk_``-capable read is to widen the route rather than freeze another
    # JWT-only allowlist entry, and nothing in the status payload is
    # human-review-only. The mutating operations (config/run/import) below stay
    # on the strict ``system.config.manage`` system-admin gate.
    _current_user: TenantPrincipal = require_permission_any_credential(_UPDATE_CHECK_READ_PERMISSION),
) -> UpdateCheckStatusPayload:
    store = SessionUpdateCheckStore(session)
    service = UpdateCheckService()
    current = await service.get_status(store, running_version=get_version())
    return UpdateCheckStatusPayload(**current.to_dict())


@router.put(
    "/config",
    dependencies=[Depends(audited("update_check_config_updated", "update_check", principal_dep=resolve_audit_principal))],
    responses={500: {"description": "Internal Server Error"}},
)
@handle_db_errors("admin.update_check.set_config")
async def set_update_check_config(
    payload: UpdateCheckConfigPayload,
    _current_user: Annotated[AuthenticatedPrincipal, require_system_permission(_UPDATE_CHECK_PERMISSION)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> UpdateCheckStatusPayload:
    _validate_feed_url(payload.feed_url)
    config = UpdateCheckConfig(
        auto_check_enabled=payload.auto_check_enabled,
        feed_url=payload.feed_url,
        interval_seconds=payload.interval_seconds,
    )
    store = SessionUpdateCheckStore(session)
    await store.set_config(config)
    service = UpdateCheckService()
    current = await service.get_status(store, running_version=get_version())
    return UpdateCheckStatusPayload(**current.to_dict())


@router.post(
    "/run",
    dependencies=[Depends(audited("update_check_run", "update_check", principal_dep=resolve_audit_principal))],
    responses={
        409: {"description": "Update check egress is disabled by FARNA_CONTROL_UPDATE_CHECK_EGRESS_ALLOWED"},
        500: {"description": "Internal Server Error"},
    },
)
@handle_db_errors("admin.update_check.run")
async def run_update_check(
    _current_user: Annotated[AuthenticatedPrincipal, require_system_permission(_UPDATE_CHECK_PERMISSION)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> UpdateCheckStatusPayload:
    store = SessionUpdateCheckStore(session)
    service = UpdateCheckService()
    try:
        current = await service.run_check(store, running_version=get_version())
    except UpdateCheckEgressDisabledError:
        raise UpdateCheckEgressDisabledHTTPError from None
    return UpdateCheckStatusPayload(**current.to_dict())


@router.post(
    "/import",
    dependencies=[Depends(audited("update_check_manifest_imported", "update_check", principal_dep=resolve_audit_principal))],
    responses={
        400: {"description": "The manifest or an artifact failed verification"},
        500: {"description": "Internal Server Error"},
    },
)
@handle_db_errors("admin.update_check.import")
async def import_update_check_manifest(
    _current_user: Annotated[AuthenticatedPrincipal, require_system_permission(_UPDATE_CHECK_PERMISSION)],
    manifest: Annotated[UploadFile, File(description="The signed RELEASE_MANIFEST.json bytes")],
    signature: Annotated[UploadFile, File(description="The RELEASE_MANIFEST.json.sig JSON")],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    artifacts: Annotated[list[UploadFile] | None, File(description="Optional artifact files named by the manifest")] = None,
) -> UpdateCheckStatusPayload:
    manifest_bytes = await manifest.read()
    signature_bytes = await signature.read()
    try:
        signature_obj: Any = json.loads(signature_bytes.decode("utf-8"))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"signature file is not valid JSON: {exc}") from None
    artifact_bytes: dict[str, bytes] = {}
    for uploaded in artifacts or []:
        artifact_bytes[uploaded.filename or ""] = await uploaded.read()
    store = SessionUpdateCheckStore(session)
    service = UpdateCheckService()
    try:
        current = await service.import_manifest(
            store,
            manifest_bytes=manifest_bytes,
            signature=signature_obj,
            artifacts=artifact_bytes,
            running_version=get_version(),
        )
    except UpdateCheckVerificationError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"manifest verification failed: {exc}") from None
    return UpdateCheckStatusPayload(**current.to_dict())


__all__ = ["router"]
