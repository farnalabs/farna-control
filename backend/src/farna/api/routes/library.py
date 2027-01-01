"""Library primitive REST API — browse, export, import, rate."""

import copy
import json
import logging
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, NoReturn, Self, TypeGuard, cast

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, Response, UploadFile, status
from pydantic import BaseModel, Field, ValidationError, model_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, ProgrammingError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from farna.api.constants import MSG_FEATURE_NOT_AVAILABLE, MSG_PRIMITIVE_NOT_FOUND, MSG_RESOURCE_ALREADY_EXISTS
from farna.api.db_error_handling import handle_db_errors, raise_session_contract_error
from farna.api.dependencies import (
    get_db_session,
    require_in_dev_operator,
    require_permission,
    require_permission_any_credential,
)
from farna.api.middleware.sensitive_mask import mask_pipeline_graph_node, resolve_and_reject_mask_sentinels
from farna.api.models.team_visibility import TeamVisibilityMixin
from farna.api.pagination_params import invalid_cursor_http_exception, validate_page
from farna.api.routes._connector_team_gate import enforce_connector_team_gate
from farna.api.routes.lifecycle_maps import LifecycleMapResponse
from farna.api.run_scope import team_boundary_blocked
from farna.api.team_scope import validate_owner_team_for_create
from farna.auth.dependencies import get_current_tenant_user
from farna.auth.jwt import TenantPrincipal
from farna.auth.permissions import (
    SECRET_USE_PERMISSION,
    PermissionDenied,
    grants_permit,
    has_effective_permission,
    resolve_required,
)
from farna.auth.team_rbac import ORG_ROLE_HIERARCHY
from farna.core.agent_version_transfer import (
    ensure_imported_agent_slug,
    is_versioned_agent_entry,
    materialize_agent_version,
)
from farna.core.audit_coverage import audited
from farna.core.audit_logger import append_audit_event
from farna.core.connector_refs import connector_ref_type_id
from farna.core.feature_flags import get_registry
from farna.core.library.risk_tiered_review import TierBackendMappingError
from farna.core.library_service import (
    BUILTIN_ORG_ID as _BUILTIN_ORG_ID,
)
from farna.core.library_service import (
    AirGapIntegrationImportError,
    BuiltinPrimitiveReadOnlyError,
    _bump_version,
    air_gap_integration_import_refusal,
    copy_to_adapt,
    get_primitive,
    get_primitive_by_slug,
    list_primitives,
    notify_importers_of_update,
)
from farna.core.library_service.grant import (
    AlreadyGrantedError,
    GrantError,
    grant_collection_agents,
)
from farna.core.library_service.grant import (
    InstallNotFoundError as GrantInstallNotFoundError,
)
from farna.core.library_service.install import (
    TRIGGERS_UNSUPPORTED_MESSAGE,
    CollectionInstallError,
    CollectionNotPublishedError,
    ConnectorBindingUnresolvedError,
    InstallTierBackendMappingNotFoundError,
    PinResolutionError,
    TierBackendMappingNotApplicableError,
    _agent_bundle_entry,
    copy_template_edge_fields,
    copy_template_node_fields,
    install_collection,
    install_collection_batch,
    install_library_item,
    materialise_connector_bindings,
    remap_template_node_references,
    set_install_tier_backend_mapping,
    template_declares_triggers,
)
from farna.core.library_service.preflight import load_install_entities
from farna.core.library_service.primitive_types import (
    COLLECTION_PIN_TYPES,
    MAX_COLLECTION_PINS,
    PRIMITIVE_TYPES,
)
from farna.core.library_service.runnability import Readiness, compute_readiness
from farna.core.library_service.uninstall import (
    InstallNotFoundError,
    UninstallError,
    uninstall_collection,
)
from farna.core.library_service.upgrade import (
    CollectionUpgradeError,
    NoUpdateAvailableError,
    UpgradeInstallNotFoundError,
    detect_collection_update,
    find_newer_version,
    upgrade_collection,
)
from farna.core.lifecycle_map.import_export import (
    PRIMITIVE_TYPE as LIFECYCLE_MAP_PRIMITIVE_TYPE,
)
from farna.core.lifecycle_map.import_export import (
    LifecycleMapBundleError,
    materialize_map_from_primitive,
)
from farna.core.lifecycle_map.validation import LifecycleMapContentError, LifecycleMapPipelineConflictError
from farna.core.pipeline_engine.git_content import GitContentRefError, validate_agent_git_content_values
from farna.core.secret_use import (
    SURFACE_PIPELINE_NODE_ENV_VAR,
    SecretUseActor,
    SecretUsePolicy,
    actor_from_principal,
    enforce_graph_secret_use,
    enforce_library_primitive_secret_use,
    record_graph_secret_ref_stamps,
    record_library_primitive_stamps,
)
from farna.core.team_visibility import (
    ModelBackendTeamMismatch,
    extract_connector_bindings,
    install_visible_to_viewer,
    model_backend_team_mismatch,
    model_backend_team_mismatch_detail,
)
from farna.core.workflow_import_export import (
    export_pipeline_bundle,
    export_pipeline_bundle_v2,
    extract_bundle_json_from_zip,
    get_existing_agent_names,
    get_existing_pipeline_names,
    materialize_import,
    resolve_connector_type,
    resolve_model_backend,
    resolve_schema,
    suggest_import_name,
)
from farna.db.crud.agent import create_agent, get_agent, list_agents_by_name
from farna.db.crud.agent_version import append_published_version
from farna.db.crud.base import PageResult
from farna.db.crud.library_primitive import (
    create_library_primitive,
    get_library_primitive,
    restore_library_primitive,
    soft_delete_library_primitive,
    update_library_primitive,
)
from farna.db.crud.model_backend import get_model_backend, list_model_backends
from farna.db.crud.pipeline import (
    create_pipeline,
    enforce_manual_node_output_schemas,
    get_pipeline,
    strip_declared_policy_gates,
)
from farna.db.crud.rating import (
    CopyToAdaptError,
    DuplicateRatingError,
    RatingCooldownError,
    SelfRatingError,
    get_rating_aggregate,
    list_abuse_reports,
    list_ratings_for_primitive,
    review_abuse_report,
    submit_abuse_report,
    submit_rating,
    update_primitive_ratings_aggregate,
)
from farna.db.crud.workspace import ensure_default_workspace
from farna.db.models.agent import _VALID_SCHEMA_PROFILES, AGENT_KINDS, Agent
from farna.db.models.collection_install import CollectionInstall
from farna.db.models.library_primitive import LibraryPrimitive
from farna.db.models.model_backend import ModelBackend
from farna.db.models.pipeline_edge import PipelineEdge
from farna.db.models.team import Team
from farna.db.rls import set_rls_org, set_rls_user_context
from farna.settings import Settings, get_settings
from farna.util import sanitise_log_value as _sanitise_log_value

_CODE_LIBRARY_SEARCH = "library.search"
_GRANT_LIBRARY_SEARCH_IN_DEV = "library.search.in_dev"
_VISIBILITY_PATTERN = "^(org|team)$"
_CODE_LIBRARY_WRITE = "library.write"
_BUILTIN_SOURCE = "farna_control"

_MSG_LIBRARY_FEATURE_TEMPORARILY_UNAVAILABLE = "The library feature is temporarily unavailable due to a database issue. Please retry."
_CODE_LIBRARY_MANAGE = "library.manage"
_CODE_LIBRARY_CREATE_PIPELINE_TEMPLATE = "library.create_pipeline_from_template_endpoint"
_CODE_LIBRARY_LIST_ABUSE_REPORTS = "library.list_abuse_reports_endpoint"
_CODE_LIBRARY_REVIEW_ABUSE_REPORT = "library.review_abuse_report_endpoint"
_CODE_LIBRARY_ONBOARDING_PIPELINE = "library.onboarding_pipeline_endpoint"
_PERMISSION_PIPELINE_CREATE = "pipeline.create"
_MSG_ORGANISATION_ID_REQUIRED = "Organisation ID required"
_TIER_BACKEND_MAPPING_DESCRIPTION = "One of the organisation's model backend ids per review tier (light, standard, deep)."


_MAX_UPLOAD_SIZE: int = 50 * 1024 * 1024  # 50 MB

router = APIRouter(prefix="/api/v1/libraries", tags=["libraries"])


def _split_primitive_types(raw: str | None) -> list[str] | None:
    """Split a comma-separated ``primitive_types`` query value into a list.

    Returns ``None`` when the value is empty so callers can treat it as
    "no type filter".
    """
    if not raw:
        return None
    types = [t.strip() for t in raw.split(",") if t.strip()]
    return types or None


def _can_access_lifecycle_map_primitives(principal: TenantPrincipal, *, dev_mode: bool = True) -> bool:
    """Return whether the caller has the retained internal lifecycle-map grant."""
    if not dev_mode:
        return False
    if ORG_ROLE_HIERARCHY.get(principal.org_role, -1) < ORG_ROLE_HIERARCHY["operator"]:
        return False
    return grants_permit(principal.key_grants, _GRANT_LIBRARY_SEARCH_IN_DEV)


def _primitive_visible_to(
    primitive: LibraryPrimitive | None,
    principal: TenantPrincipal,
) -> TypeGuard[LibraryPrimitive]:
    """Return whether *primitive* is readable by the caller (FAR-2682).

    Two kinds of primitive are visible: a row owned by the caller's own
    organisation, and an in-code built-in primitive, which lives in the fixed
    sentinel organisation and is "visible to every organisation" by design
    (ADR 032 §4). The resolver (:func:`get_primitive`) already applies both, so
    this is defence-in-depth: on a deployment whose connection role bypasses RLS
    (BYPASSRLS / break-glass) an org-scoped lookup can surface a foreign row, and
    a by-id read must 404 it rather than serialise it. Same terms as the
    FAR-2681 composite-template guard.

    A ``TypeGuard`` so a true result also narrows the ORM row for the caller.
    """
    if primitive is None:
        return False
    owner = primitive.organisation_id
    if owner not in (principal.organisation_id, _BUILTIN_ORG_ID):
        return False
    # ADR 070 §5 / FAR-681: ``library_primitives`` carries
    # ``rls_team_isolation`` keyed on the KEY OWNER's memberships, not on the
    # key's own team. A team-A-scoped key whose owner is also in team B must
    # not read team B's team-private primitive, so the request applies the same
    # credential boundary the run surfaces share (org-level rows stay visible).
    return not team_boundary_blocked(
        getattr(principal, "team_id", None),
        primitive.owner_team_id,
    )


def _install_visible_to(
    install: CollectionInstall,
    principal: TenantPrincipal,
) -> bool:
    """Whether *install* is readable by the caller (FAR-2883).

    Delegates to the ONE shared boundary predicate
    (``core.team_visibility.install_visible_to_viewer``) so the core batch
    primitive and every REST route cannot drift. An org-scoped install
    (``owner_team_id IS NULL``) stays visible to everyone; a team-bound
    credential outside the owning team is refused.
    """
    return install_visible_to_viewer(install.owner_team_id, getattr(principal, "team_id", None))


async def _resolve_visible_install(
    session: AsyncSession,
    principal: TenantPrincipal,
    install_id: uuid.UUID,
    *,
    org_id: uuid.UUID,
    collection_id: uuid.UUID | None = None,
) -> CollectionInstall:
    """Load an install and enforce the org, collection and team boundary.

    THE shared resolver for the install-scoped routes (FAR-2883). A row that is
    absent, soft-deleted, in another organisation, for another collection, or
    owned by a team the caller cannot see answers the SAME 404, so a caller
    cannot probe for the existence of a team-private install it may not read.
    """
    install = await session.get(CollectionInstall, install_id)
    if install is None or install.deleted_at is not None or install.organisation_id != org_id or (collection_id is not None and install.collection_id != collection_id) or not _install_visible_to(install, principal):
        detail = f"Install {install_id} not found"
        if collection_id is not None:
            detail = f"Install {install_id} not found for collection {collection_id}"
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=detail)
    return install


async def _require_readable_primitive(
    session: AsyncSession,
    principal: TenantPrincipal,
    primitive_id: uuid.UUID,
) -> LibraryPrimitive:
    """Resolve *primitive_id* for a READ, or 404 (FAR-2682).

    A read that is refused must be indistinguishable from a read of a missing
    id: absent, foreign-org and lifecycle-map-hidden primitives all answer 404
    with the same message, so the route never reveals that a primitive exists
    in another tenant.
    """
    primitive = await get_primitive(session, principal.organisation_id, primitive_id)
    if not _primitive_visible_to(primitive, principal):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=MSG_PRIMITIVE_NOT_FOUND)
    _reject_lifecycle_map_primitive_access(
        principal,
        primitive,
        dev_mode=getattr(get_settings(), "dev_mode", True),
    )
    return primitive


def _reject_lifecycle_map_primitive_access(
    principal: TenantPrincipal,
    primitive: LibraryPrimitive | None,
    *,
    dev_mode: bool,
) -> None:
    """Reject direct mutation/copy of lifecycle-map primitives outside dev mode."""
    if primitive is not None and primitive.primitive_type == LIFECYCLE_MAP_PRIMITIVE_TYPE and not _can_access_lifecycle_map_primitives(principal, dev_mode=dev_mode):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=MSG_PRIMITIVE_NOT_FOUND,
        )


def _require_lifecycle_map_internal_access(principal: TenantPrincipal) -> None:
    """Require the existing operator/grant/developer-mode gate for lifecycle maps."""
    require_in_dev_operator(
        principal,
        _GRANT_LIBRARY_SEARCH_IN_DEV,
        require_dev_mode=True,
        settings=get_settings(),
    )


async def _require_lifecycle_map_primitive_access(
    session: AsyncSession,
    principal: TenantPrincipal,
    primitive_id: uuid.UUID,
) -> None:
    """Hide ratings and abuse reports for lifecycle-map primitives."""
    primitive = await get_primitive(session, principal.organisation_id, primitive_id)
    if (
        primitive is not None
        and primitive.primitive_type == LIFECYCLE_MAP_PRIMITIVE_TYPE
        and not _can_access_lifecycle_map_primitives(
            principal,
            dev_mode=getattr(get_settings(), "dev_mode", True),
        )
    ):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=MSG_PRIMITIVE_NOT_FOUND)


def _filter_lifecycle_map_types(
    principal: TenantPrincipal,
    primitive_type: str | None,
    primitive_types: list[str] | None,
    *,
    dev_mode: bool = True,
) -> tuple[str | None, str | None]:
    """Hide lifecycle-map primitives from ordinary library callers at the query boundary."""
    if _can_access_lifecycle_map_primitives(principal, dev_mode=dev_mode):
        return primitive_type, ",".join(primitive_types) if primitive_types is not None else None
    if primitive_type == LIFECYCLE_MAP_PRIMITIVE_TYPE:
        return "__hidden_lifecycle_map__", None
    if not primitive_types:
        # ``None`` (no filter) and ``[]`` (separator-only value) both mean "no
        # type restriction requested". Neither may clear the filter entirely,
        # or every primitive type (including lifecycle_map) leaks through.
        return None, ",".join(ptype for ptype in PRIMITIVE_TYPES if ptype != LIFECYCLE_MAP_PRIMITIVE_TYPE)
    filtered_types = [ptype for ptype in primitive_types if ptype != LIFECYCLE_MAP_PRIMITIVE_TYPE]
    if filtered_types:
        return primitive_type, ",".join(filtered_types)
    return "__hidden_lifecycle_map__", None


def _conflict_error() -> HTTPException:
    """HTTP 409 for a resource that already exists (e.g. slug collision)."""
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail=MSG_RESOURCE_ALREADY_EXISTS,
    )


def _not_implemented_error() -> HTTPException:
    """HTTP 501 when the library tables/migrations are not yet present."""
    return HTTPException(
        status_code=status.HTTP_501_NOT_IMPLEMENTED,
        detail=MSG_FEATURE_NOT_AVAILABLE,
    )


def _unavailable_error() -> HTTPException:
    """HTTP 503 for a transient database failure while serving the library."""
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail=_MSG_LIBRARY_FEATURE_TEMPORARILY_UNAVAILABLE,
    )


async def _set_rls_context(session: AsyncSession, principal: TenantPrincipal) -> None:
    """Establish the org + user RLS context for a library transaction."""
    await set_rls_org(session, principal.organisation_id)
    await set_rls_user_context(session, principal.account_id, principal.org_role)


@dataclass(frozen=True)
class _PrimitiveListQuery:
    """Grouped query parameters for the library browse endpoint."""

    page: int
    page_size: int
    cursor: str | None
    primitive_type: str | None
    primitive_types: str | None
    search: str | None
    source: str | None
    include_in_dev: bool


@dataclass(frozen=True)
class _BundleResolution:
    """Collected state produced by resolving an import bundle."""

    pipeline_name: str
    warnings: list[str]
    resolved_schemas: list[dict[str, Any]]
    resolved_connectors: list[dict[str, Any]]
    resolved_model_backends: list[dict[str, Any]]
    name_conflicts: list[dict[str, str]]
    available_teams: list[dict[str, Any]]


def _require_organisation_id(principal: TenantPrincipal) -> uuid.UUID:
    """Return the principal's organisation id or reject the request."""
    if principal.organisation_id is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=_MSG_ORGANISATION_ID_REQUIRED,
        )
    return principal.organisation_id


def _secret_use_allowed(principal: TenantPrincipal) -> bool:
    """Whether the caller effectively holds ``secret.use`` for secret refs."""
    return has_effective_permission(
        principal.org_role,
        principal.key_grants,
        SECRET_USE_PERMISSION,
        kill_switch_eligible=False,
    )


# ---------------------------------------------------------------------------
# Pydantic models
# ---------------------------------------------------------------------------


def _trust_tier_for(source: str, verified: bool | None) -> str | None:
    """Compute the trust tier label from a primitive's provenance."""
    if source == _BUILTIN_SOURCE:
        return _BUILTIN_SOURCE
    if source == "registry" and verified is True:
        return "green"
    if source == "registry":
        return "amber"
    return None


class LibraryPrimitiveResponse(BaseModel):
    id: uuid.UUID
    organisation_id: uuid.UUID
    source: str
    primitive_type: str
    name: str
    slug: str
    description: str | None
    author: str
    version: str
    tags: list[str]
    content_json: dict[str, Any]
    source_url: str | None
    forked_from: uuid.UUID | None
    checksum: str | None
    ed25519_signature: str | None
    verified: bool | None
    trust_tier: str | None = None
    tier: str = "native"
    download_count: int | None
    average_rating: float | None
    review_count: int | None
    owner_team_id: uuid.UUID | None
    visibility: str
    created_by: uuid.UUID | None = Field(default=None, validation_alias="account_id")
    auto_update: bool = True
    status: str | None = None
    manifest_pins: list[dict[str, Any]] | None = None
    trust_header: dict[str, Any] | None = None
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True, "populate_by_name": True}

    @model_validator(mode="after")
    def _compute_trust_tier(self) -> Self:
        self.trust_tier = _trust_tier_for(self.source, self.verified)
        return self

    @model_validator(mode="after")
    def _mask_composite_graph_credentials(self) -> Self:
        """Mask credential-bearing node fields in a composite primitive's content (FAR-1380).

        A ``composite`` library primitive stores its sub-pipeline graph in
        ``content_json`` with the SAME credential-bearing node fields
        (``env_vars`` / ``context_files`` / ``composite_parameter_values`` /
        ``parameter_overrides``) a pipeline graph stores — so anyone holding
        ``library.search`` could read a contributor's plaintext credentials
        back out of the library. Every read surface that serialises a
        ``LibraryPrimitiveResponse`` (list, get, create, patch, delete, restore,
        adapt, contribute/list/publish)
        passes through this validator, so the shipped
        :func:`farna.api.middleware.sensitive_mask.mask_pipeline_graph_node`
        per-node masker covers them all at one chokepoint. Non-composite
        primitives pass through untouched; a masker failure is impossible to
        leak through (``mask_pipeline_graph_node`` scrubs fail-closed).
        """
        if self.primitive_type != "composite":
            return self
        content = self.content_json
        nodes = content.get("nodes")
        if not isinstance(nodes, list):
            return self
        masked_content = dict(content)
        masked_content["nodes"] = [mask_pipeline_graph_node(n) if isinstance(n, dict) else n for n in nodes]
        self.content_json = masked_content
        return self


class LibraryPrimitiveListResponse(BaseModel):
    items: list[LibraryPrimitiveResponse]
    total: int
    page: int
    page_size: int
    next_cursor: str | None = None
    has_more: bool = False


_PRIMITIVE_TYPE_PATTERN = f"^({'|'.join(PRIMITIVE_TYPES)})$"


_COMPOSITE_CONTENT_KEYS = ("nodes", "edges")


def _assert_composite_content_json(primitive_type: str, content_json: dict[str, Any] | None) -> None:
    """Reject a composite primitive whose ``content_json`` lacks the graph body.

    A ``composite`` primitive's ``content_json`` is the sub-pipeline graph
    (``{"nodes": [...], "edges": [...]}``) that ``_build_pipeline_from_template``
    and the composite routes consume. Reject a payload missing either key at the
    boundary (422) instead of persisting a broken primitive.
    """
    if primitive_type != "composite":
        return
    content = content_json or {}
    for key in _COMPOSITE_CONTENT_KEYS:
        if key not in content or not isinstance(content[key], list):
            raise ValueError(f"content_json for primitive_type 'composite' must include a '{key}' list")


class LibraryPrimitiveCreate(TeamVisibilityMixin):
    primitive_type: str = Field(pattern=_PRIMITIVE_TYPE_PATTERN)
    name: str = Field(min_length=1, max_length=255)
    slug: str = Field(min_length=1, max_length=255)
    description: str | None = Field(default=None, max_length=2000)
    tags: list[str] = Field(default_factory=list)
    content_json: dict[str, Any]
    owner_team_id: uuid.UUID | None = None
    visibility: str = Field(default="org", pattern=_VISIBILITY_PATTERN)
    tier: Literal["native", "preview", "in_dev"] = Field(default="native")

    @model_validator(mode="after")
    def _validate_composite_content_json(self) -> Self:
        """Composite primitives store a graph body; reject a structurally empty one."""
        _assert_composite_content_json(self.primitive_type, self.content_json)
        return self


class LibraryPrimitiveUpdate(TeamVisibilityMixin):
    name: str | None = Field(default=None, min_length=1, max_length=255)
    description: str | None = Field(default=None, max_length=2000)
    tags: list[str] | None = None
    content_json: dict[str, Any] | None = None
    owner_team_id: uuid.UUID | None = None
    visibility: str | None = Field(default=None, pattern=_VISIBILITY_PATTERN)
    auto_update: bool | None = None
    tier: Literal["native", "preview", "in_dev"] | None = None


class RatingSubmit(BaseModel):
    thumbs_up: bool
    comment: str | None = Field(default=None, max_length=2000)


class RatingResponse(BaseModel):
    """One rating as the API renders it.

    ``account_id`` mirrors the ``PrimitiveRating`` ORM column exactly (an
    earlier ``user_id`` name had no ORM counterpart, so ``model_validate``
    failed on every real row); ``None`` for an anonymous/removed account.
    """

    id: uuid.UUID
    primitive_id: uuid.UUID
    account_id: uuid.UUID | None
    thumbs_up: bool
    comment: str | None
    created_at: datetime

    model_config = {"from_attributes": True}


class RatingAggregateResponse(BaseModel):
    average_rating: float | None
    review_count: int


class RatingListResponse(BaseModel):
    items: list[RatingResponse]
    total: int


class AbuseReportSubmit(BaseModel):
    rating_id: uuid.UUID | None = None
    reason: str = Field(..., min_length=10, max_length=500)


class AbuseReportResponse(BaseModel):
    """The 201 body of ``POST /{primitive_id}/ratings/abuse``.

    ``reporter_account_id`` mirrors the ``PrimitiveAbuseReport`` ORM column
    exactly (an earlier ``reporter_user_id`` name had no ORM counterpart, so
    ``model_validate`` raised ``ValidationError`` — which ``handle_db_errors``
    maps to 422 — on every real report).
    """

    id: uuid.UUID
    primitive_id: uuid.UUID
    rating_id: uuid.UUID | None
    reporter_account_id: uuid.UUID | None
    reason: str
    status: str
    created_at: datetime

    model_config = {"from_attributes": True}


class AbuseReportQueueItem(BaseModel):
    """One report as the moderation queue renders it.

    Field names mirror the ``PrimitiveAbuseReport`` ORM columns exactly, so
    this shape validates against a real, flushed row.
    """

    id: uuid.UUID
    primitive_id: uuid.UUID
    rating_id: uuid.UUID | None
    reporter_account_id: uuid.UUID | None
    reason: str
    status: str
    reviewed_at: datetime | None
    reviewer_account_id: uuid.UUID | None
    created_at: datetime

    model_config = {"from_attributes": True}


class AbuseReportQueueResponse(BaseModel):
    items: list[AbuseReportQueueItem]
    total: int


class AbuseReportResolveRequest(BaseModel):
    """The moderation decision to RECORD on a report.

    ``reviewed`` — the report is upheld (the flagged rating was judged to
    violate the rules); ``dismissed`` — the report is rejected. Either value
    only stamps ``status`` / ``reviewed_at`` / ``reviewer_account_id`` on the
    REPORT row: resolving a report does NOT remove, hide or alter the rating
    it points at. There is no rating-delete path in the product, and adding
    one is a separate product decision.
    """

    status: Literal["reviewed", "dismissed"]


class ImportBundleResponse(BaseModel):
    warnings: list[str] = Field(default_factory=list)
    pipeline_name: str
    bundle_json: str = ""
    resolved_schemas: list[dict[str, Any]] = Field(default_factory=list)
    resolved_connectors: list[dict[str, Any]] = Field(default_factory=list)
    resolved_model_backends: list[dict[str, Any]] = Field(default_factory=list)
    name_conflicts: list[dict[str, str]] = Field(default_factory=list)
    available_teams: list[dict[str, Any]] = Field(default_factory=list)


class ImportConfirmRequest(BaseModel):
    bundle_json: str
    owner_team_id: uuid.UUID | None = None
    schema_overrides: dict[str, str] | None = None
    schema_version_overrides: dict[str, str] | None = None
    connector_overrides: dict[str, str] | None = None
    model_backend_overrides: dict[str, str] | None = None
    pipeline_name_override: str | None = None


class CopyToAdaptRequest(BaseModel):
    target_team_id: uuid.UUID | None = None


class AnalyseBundleRequest(BaseModel):
    bundle: dict[str, Any]


class CreatePipelineFromTemplateRequest(BaseModel):
    name: str | None = Field(
        None,
        min_length=1,
        max_length=255,
        description="Overrides the template's default pipeline name",
    )
    description: str | None = Field(
        None,
        max_length=2000,
        description="Overrides the template's default description",
    )
    model_backend_id: uuid.UUID | None = Field(
        default=None,
        description="The organisation's active model backend id for a materialised companion agent.",
    )


class PipelineFromTemplateResponse(BaseModel):
    id: uuid.UUID
    organisation_id: uuid.UUID
    name: str
    description: str | None
    visibility: str
    template_source_id: uuid.UUID
    agent_count: int
    edge_count: int
    ready_to_run: bool
    created_at: datetime
    updated_at: datetime


# ---------------------------------------------------------------------------
# Library Collection authoring (FAR-760)
# ---------------------------------------------------------------------------
#
# FAR-2839: the ``library_collection`` flag (default-OFF) is an AUTHORING-ONLY
# gate. Composing a bespoke collection is an opt-in experiment, but the flag
# must never hide what the product already ships, so the whole CONSUMPTION side
# is deliberately UNGATED: install, uninstall, the install reads, the update
# preview / upgrade and the onboarding-pipeline install all work on a default
# organisation, which can therefore install, update and remove any bundled
# one-click collection (including from the onboarding wizard).
#
# Exactly these collection routes call the helper below:
#   POST  /libraries/collections                          (create a draft)
#   PATCH /libraries/collections/{primitive_id}           (update a draft)
#   POST  /libraries/collections/{primitive_id}/publish   (publish a draft)
#   POST  /libraries/collections/{primitive_id}/versions  (create next version)
# A bespoke collection is also reachable through the generic
# ``POST /api/v1/libraries`` with ``primitive_type=library_collection``; that
# shared CRUD route is intentionally NOT gated here (out of scope for FAR-2839).

_COLLECTION_PIN_TYPES_ALLOWED = COLLECTION_PIN_TYPES


async def _require_library_collection_flag(org_id: uuid.UUID) -> None:
    """Reject the request when the ``library_collection`` feature flag is off.

    AUTHORING-ONLY (FAR-2839). Call this from exactly four collection routes:
    create (``POST /libraries/collections``), update
    (``PATCH /libraries/collections/{primitive_id}``), publish
    (``POST /libraries/collections/{primitive_id}/publish``) and version-create
    (``POST /libraries/collections/{primitive_id}/versions``). Never wire it
    into install, uninstall, the install reads, or the update preview/upgrade:
    those are consumption, and a shipped, already-published collection must be
    installable, upgradable and removable on a default organisation.
    """
    registry = get_registry()
    if not await registry.resolve_flag("library_collection", org_id=org_id):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Library collections are not enabled for this organisation",
        )


class CollectionPin(BaseModel):
    slug: str = Field(..., min_length=1, max_length=255)
    version: str = Field(..., min_length=1, max_length=50)


class CollectionCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)
    slug: str = Field(..., min_length=1, max_length=255)
    description: str | None = Field(default=None, max_length=2000)
    manifest_pins: list[CollectionPin] = Field(default_factory=list)
    owner_team_id: uuid.UUID | None = None
    visibility: str = Field(default="org", pattern=_VISIBILITY_PATTERN)


class CollectionUpdateRequest(BaseModel):
    manifest_pins: list[CollectionPin] = Field(default_factory=list)


class CollectionResponse(BaseModel):
    id: uuid.UUID
    organisation_id: uuid.UUID
    name: str
    slug: str
    description: str | None
    status: str | None
    version: str | None = None
    manifest_pins: list[dict[str, Any]] | None
    trust_header: dict[str, Any] | None
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


async def _lookup_pin_primitive(
    session: AsyncSession,
    org_id: uuid.UUID,
    slug: str,
    version: str,
) -> LibraryPrimitive | None:
    """Resolve a manifest pin's slug@version to its backing primitive.

    Returns ``None`` only when the primitive genuinely does not exist. A
    database failure is NOT folded into that ``None`` (FAR-1483): it
    propagates to the caller, where the route's ``except SQLAlchemyError``
    arm logs it and answers 503. Swallowing here made a DB outage
    indistinguishable from a bad pin, so the publish endpoint reported a
    misleading 422 "unknown primitive" while the database was down.
    """
    stmt = select(LibraryPrimitive).where(
        LibraryPrimitive.organisation_id == org_id,
        LibraryPrimitive.slug == slug,
        LibraryPrimitive.version == version,
    )
    result = await session.execute(stmt)
    return result.scalar_one_or_none()


async def _validate_manifest_pins(
    pins: list[dict[str, Any]],
    session: AsyncSession,
    org_id: uuid.UUID,
) -> list[str]:
    """Validate collection manifest pins per ADR 032.

    Returns a list of error messages (empty = valid). Each pin must resolve to an
    existing primitive of an allowed type (see COLLECTION_PIN_TYPES); disallowed
    types (composite/integration/lifecycle_map) are rejected.
    """
    errors: list[str] = []
    if not pins:
        errors.append("manifest_pins must not be empty")
        return errors
    if len(pins) > MAX_COLLECTION_PINS:
        errors.append(f"manifest_pins must not exceed {MAX_COLLECTION_PINS} items")
        return errors

    seen: set[tuple[str, str]] = set()
    for pin in pins:
        slug = pin.get("slug", "")
        version = pin.get("version", "")
        if not slug or not version:
            errors.append(f"pin must have non-empty slug and version: {pin}")
            continue
        key = (slug, version)
        if key in seen:
            errors.append(f"duplicate pin: {slug}@{version}")
            continue
        seen.add(key)

        prim = await _lookup_pin_primitive(session, org_id, slug, version)
        if prim is None:
            errors.append(f"pin references unknown primitive: {slug}@{version}")
            continue
        if prim.primitive_type not in _COLLECTION_PIN_TYPES_ALLOWED:
            errors.append(
                f"Pin type '{prim.primitive_type}' is not allowed in collections. Allowed types: {', '.join(sorted(_COLLECTION_PIN_TYPES_ALLOWED))}",
            )

    return errors


def _collection_response(prim: LibraryPrimitive) -> CollectionResponse:
    """Build a CollectionResponse from a LibraryPrimitive ORM instance."""
    return CollectionResponse(
        id=prim.id,
        organisation_id=prim.organisation_id,
        name=prim.name,
        slug=prim.slug,
        description=prim.description,
        status=prim.status,
        version=prim.version,
        manifest_pins=prim.manifest_pins,
        trust_header=prim.trust_header,
        created_at=prim.created_at,
        updated_at=prim.updated_at,
    )


async def _load_draft_collection(
    session: AsyncSession,
    org_id: uuid.UUID,
    primitive_id: uuid.UUID,
) -> LibraryPrimitive:
    """Fetch a collection primitive and enforce it is a draft collection.

    Raises 404 when the primitive is absent, 400 when it is not a
    ``library_collection`` primitive, and 400 when it is not in the ``draft``
    state (only draft collections can be mutated or published). Centralised so
    the update/publish endpoints share a single validation path.

    FAR-2696: the resolver is org-clamped with ``explicit_org_filter``. Both
    callers WRITE to the row they load (update its pins, or publish it), so on
    a ``BYPASSRLS`` connection an id-only read would let a caller mutate
    another organisation's draft. The clamp makes a foreign id a 404.
    """
    prim = await get_primitive(session, org_id, primitive_id, explicit_org_filter=org_id)
    if prim is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Primitive {primitive_id} not found",
        )
    if prim.primitive_type != "library_collection":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Not a collection primitive",
        )
    if prim.status != "draft":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Cannot mutate a collection with status '{prim.status}'",
        )
    return prim


# ---------------------------------------------------------------------------
# List / Browse
# ---------------------------------------------------------------------------


_log = logging.getLogger(__name__)


@router.get("")
@handle_db_errors("library.list_library_primitives_endpoint")
async def list_library_primitives_endpoint(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    cursor: str | None = Query(default=None),
    primitive_type: str | None = None,
    primitive_types: str | None = None,
    search: str | None = None,
    # ``source`` stays accepted for compatibility; ``community`` is retired
    # (legacy rows are soft-deleted) and resolves to an empty result (FAR-2592).
    source: str | None = None,
    include_in_dev: bool = Query(default=False, description="Include in_dev tier items (default excludes them)"),
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_LIBRARY_SEARCH),
) -> LibraryPrimitiveListResponse:
    if include_in_dev:
        require_in_dev_operator(principal, _GRANT_LIBRARY_SEARCH_IN_DEV)
    validate_page(page)
    dev_mode = getattr(get_settings(), "dev_mode", True)
    requested_types = _split_primitive_types(primitive_types)
    if primitive_types and requested_types is None:
        requested_types = []
    if primitive_type is not None and requested_types is None and primitive_type != LIFECYCLE_MAP_PRIMITIVE_TYPE:
        filtered_primitive_type: str | None = primitive_type
        filtered_primitive_types: str | None = None
    else:
        filtered_primitive_type, filtered_primitive_types = _filter_lifecycle_map_types(
            principal,
            primitive_type,
            requested_types,
            dev_mode=dev_mode,
        )
    query = _PrimitiveListQuery(
        page=page,
        page_size=page_size,
        cursor=cursor,
        primitive_type=filtered_primitive_type,
        primitive_types=filtered_primitive_types,
        search=search,
        source=source,
        include_in_dev=include_in_dev,
    )
    result = await _fetch_primitives(session, principal, query)
    items = _validate_primitive_items(result.items)
    return _build_primitive_list_response(items, result)


def _validate_primitive_items(items: list[LibraryPrimitive]) -> list[LibraryPrimitiveResponse]:
    """Validate ORM primitives into response models, mapping failures to HTTP 500."""
    try:
        return [LibraryPrimitiveResponse.model_validate(p) for p in items]
    except Exception:
        _log.exception("LibraryPrimitiveResponse.model_validate failed on %d items", len(items))
        if items:
            _log.exception(
                "first item type=%s id=%s",
                type(items[0]).__name__,
                getattr(items[0], "id", "?"),
            )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to parse library primitives. The schema may be out of sync with the database.",
        ) from None


def _build_primitive_list_response(
    items: list[LibraryPrimitiveResponse],
    result: PageResult[LibraryPrimitive],
) -> LibraryPrimitiveListResponse:
    """Build the paged list response, mapping construction failures to HTTP 500."""
    try:
        return LibraryPrimitiveListResponse(
            items=items,
            total=result.total,
            page=result.page,
            page_size=result.page_size,
            next_cursor=result.next_cursor,
            has_more=result.has_more,
        )
    except Exception:
        _log.exception("LibraryPrimitiveListResponse construction failed")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to build library primitives response.",
        ) from None


async def _fetch_primitives(
    session: AsyncSession,
    principal: TenantPrincipal,
    query: _PrimitiveListQuery,
) -> PageResult[LibraryPrimitive]:
    """Query the library primitives list, translating DB failures to HTTP errors."""
    try:
        async with session.begin():
            await _set_rls_context(session, principal)
            return await list_primitives(
                session,
                principal.organisation_id,
                primitive_type=query.primitive_type,
                primitive_types=(query.primitive_types if isinstance(query.primitive_types, list) else _split_primitive_types(query.primitive_types)),
                search=query.search,
                page=query.page,
                page_size=query.page_size,
                source=query.source,
                cursor=query.cursor,
                excluded_tiers=[] if query.include_in_dev else None,
                # ADR 070 §5: the DB policy on ``library_primitives`` keys its
                # team arm on the KEY OWNER's memberships, not on the
                # credential's own team. This route is gated on
                # ``require_permission`` (JWT-only), so ``principal.team_id`` is
                # None today and the clamp is a no-op — but it is the same
                # boundary the by-id read applies via ``_primitive_visible_to``
                # (FAR-2682), and it keeps the listing correct if the route ever
                # admits a team-scoped credential.
                team_id=getattr(principal, "team_id", None),
            )
    except ProgrammingError:
        _log.exception("library.list_library_primitives_endpoint")
        _log.warning(
            "list_library_primitives_endpoint: ProgrammingError — missing DB table or migration",
            exc_info=True,
        )
        raise _not_implemented_error() from None
    except SQLAlchemyError:
        _log.exception("list_library_primitives_endpoint: SQLAlchemyError — transient DB failure")
        raise _unavailable_error() from None
    except ValueError as exc:
        # Only a supplied cursor the keyset paginator refuses is a client
        # error; any other ValueError keeps its existing handling.
        mapped_cursor_error = invalid_cursor_http_exception(exc, cursor_supplied=query.cursor is not None)
        if mapped_cursor_error is None:
            raise
        raise mapped_cursor_error from None
    except HTTPException:
        raise
    except Exception:
        _log.exception("list_library_primitives_endpoint: unexpected error")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="An unexpected error occurred while listing library primitives.",
        ) from None


@router.get("/ping")
@handle_db_errors("library.ping")
async def ping() -> dict[str, bool]:
    return {"pong": True}


# FAR-2682: any-credential read. The data a permitted ``mk_`` key can already
# reach through another route includes this one: a ``composite`` primitive's
# ``content_json`` is a masked sub-pipeline graph, and the composite-template
# by-id read (``GET /api/v1/composite-templates/{id}``) accepts the same key on
# the same viewer-level read (FAR-2681). The permission assertion is unchanged
# (``library.search`` -> viewer; kill-switch and grant-set legs still apply).
# ``_primitive_visible_to`` is a defence-in-depth guard for a deployment running
# without RLS. Recorded as a comment: a handler docstring would become the
# public OpenAPI description.
@router.get("/{primitive_id}")
@handle_db_errors("library.get_library_primitive_endpoint")
async def get_library_primitive_endpoint(
    primitive_id: uuid.UUID,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission_any_credential(_CODE_LIBRARY_SEARCH),
) -> LibraryPrimitiveResponse:
    try:
        async with session.begin():
            await _set_rls_context(session, principal)
            primitive = await get_primitive(session, principal.organisation_id, primitive_id)
            if primitive is not None and (
                not _primitive_visible_to(primitive, principal)
                or (
                    primitive.primitive_type == LIFECYCLE_MAP_PRIMITIVE_TYPE
                    and not _can_access_lifecycle_map_primitives(
                        principal,
                        dev_mode=getattr(get_settings(), "dev_mode", True),
                    )
                )
            ):
                primitive = None
    except IntegrityError:
        _log.exception("library.get_library_primitive_endpoint")
        raise _conflict_error() from None
    except ProgrammingError:
        _log.exception("library.get_library_primitive_endpoint")
        raise _not_implemented_error() from None
    except SQLAlchemyError:
        _log.exception("get_library_primitive_endpoint: SQLAlchemyError")
        raise _unavailable_error() from None
    if primitive is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Primitive {primitive_id} not found",
        )
    return LibraryPrimitiveResponse.model_validate(primitive)


# ---------------------------------------------------------------------------
# Create / Update / Delete
# ---------------------------------------------------------------------------


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(audited("library_primitive_created", "library_primitive", principal_dep=get_current_tenant_user))],
)
@handle_db_errors("library.create_library_primitive_endpoint")
async def create_library_primitive_endpoint(
    req: LibraryPrimitiveCreate,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_LIBRARY_MANAGE),
) -> LibraryPrimitiveResponse:
    try:
        async with session.begin():
            await _set_rls_context(session, principal)
            await validate_owner_team_for_create(session, principal, req.owner_team_id)
            if req.primitive_type == LIFECYCLE_MAP_PRIMITIVE_TYPE:
                _require_lifecycle_map_internal_access(principal)
            existing = await get_primitive_by_slug(session, principal.organisation_id, req.primitive_type, req.slug)
            if existing is not None:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Primitive with type '{req.primitive_type}' and slug '{req.slug}' already exists",
                )
            write_content = req.content_json
            if req.primitive_type == "composite" and isinstance(write_content.get("nodes"), list):
                # FAR-1374 parity: resolve masked echoes first (a create has no
                # stored counterpart to resolve against), then fail closed with
                # 422 on any sentinel the resolve could not map — composite
                # sub-graphs store the caller's declared credential values
                # as-is, and a submitted mask sentinel is never persisted.
                write_content = dict(write_content)
                write_content["nodes"] = resolve_and_reject_mask_sentinels(list(write_content["nodes"]), None)
            await enforce_library_primitive_secret_use(
                session,
                actor=actor_from_principal(principal),
                org_id=principal.organisation_id,
                resource_id=None,
                incoming_content=write_content,
                stored_content=None,
                operation="library.create_primitive",
                is_new_resource=True,
            )
            prim = await create_library_primitive(
                session,
                org_id=principal.organisation_id,
                source="local",
                primitive_type=req.primitive_type,
                name=req.name,
                slug=req.slug,
                description=req.description,
                author=principal.account_id.hex,
                version="1.0",
                tags=req.tags,
                content_json=write_content,
                source_url=None,
                forked_from=None,
                checksum=None,
                ed25519_signature=None,
                verified=None,
                download_count=None,
                average_rating=None,
                review_count=None,
                owner_team_id=req.owner_team_id,
                visibility=req.visibility,
                account_id=principal.account_id,
                tier=req.tier,
            )
            await record_library_primitive_stamps(
                session,
                org_id=principal.organisation_id,
                resource_id=prim.id,
                content=write_content,
            )
    except IntegrityError:
        _log.exception("library.create_library_primitive_endpoint")
        _log.warning(
            "create_library_primitive_endpoint: IntegrityError — slug collision on %s/%s",
            _sanitise_log_value(req.primitive_type),
            _sanitise_log_value(req.slug),
            exc_info=True,
        )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Primitive with type '{req.primitive_type}' and slug '{req.slug}' already exists",
        ) from None
    except ProgrammingError:
        _log.exception("library.create_library_primitive_endpoint")
        raise _not_implemented_error() from None
    except SQLAlchemyError:
        _log.exception("create_library_primitive_endpoint: SQLAlchemyError")
        raise _unavailable_error() from None
    return LibraryPrimitiveResponse.model_validate(prim)


@router.patch(
    "/{primitive_id}",
    dependencies=[Depends(audited("library_primitive_updated", "library_primitive", principal_dep=get_current_tenant_user))],
)
@handle_db_errors("library.update_library_primitive_endpoint")
async def update_library_primitive_endpoint(  # NOSONAR S3776 - one update endpoint; each branch maps one documented primitive update arm
    primitive_id: uuid.UUID,
    req: LibraryPrimitiveUpdate,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_LIBRARY_MANAGE),
) -> LibraryPrimitiveResponse:
    updates = req.model_dump(exclude_unset=True)
    try:
        async with session.begin():
            await _set_rls_context(session, principal)
            existing = await get_library_primitive(session, primitive_id)
            if existing is not None:
                _reject_lifecycle_map_primitive_access(
                    principal,
                    existing,
                    dev_mode=getattr(get_settings(), "dev_mode", True),
                )

            if "content_json" in updates and existing is not None:
                try:
                    _assert_composite_content_json(existing.primitive_type, updates["content_json"])
                except ValueError as exc:
                    raise HTTPException(
                        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                        detail=str(exc),
                    ) from None
                if existing.primitive_type == "composite" and isinstance(updates["content_json"].get("nodes"), list):
                    # FAR-1181 + FAR-1374 parity: a PATCH round-tripping the
                    # masked GET resolves mask echoes against the stored
                    # composite sub-graph BEFORE the write (the echo is
                    # restored to the stored value), and a sentinel the
                    # resolve cannot map is refused 422 instead of being
                    # dropped or persisted.
                    updates["content_json"] = dict(updates["content_json"])
                    updates["content_json"]["nodes"] = resolve_and_reject_mask_sentinels(
                        list(updates["content_json"]["nodes"]),
                        [n for n in (existing.content_json or {}).get("nodes", []) if isinstance(n, dict)],
                    )
            if "content_json" in updates and existing is not None:
                await enforce_library_primitive_secret_use(
                    session,
                    actor=actor_from_principal(principal),
                    org_id=principal.organisation_id,
                    resource_id=existing.id,
                    incoming_content=updates["content_json"],
                    stored_content=existing.content_json,
                    operation="library.update_primitive",
                )
            prim = await update_library_primitive(session, primitive_id, updates)
            if prim is not None:
                await session.refresh(prim)
    except IntegrityError:
        _log.exception("library.update_library_primitive_endpoint")
        raise _conflict_error() from None
    except ProgrammingError:
        _log.exception("library.update_library_primitive_endpoint")
        raise _not_implemented_error() from None
    except SQLAlchemyError:
        _log.exception("update_library_primitive_endpoint: SQLAlchemyError")
        raise _unavailable_error() from None
    if prim is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Primitive {primitive_id} not found",
        )
    return LibraryPrimitiveResponse.model_validate(prim)


@router.delete(
    "/{primitive_id}",
    dependencies=[Depends(audited("library_primitive_deleted", "library_primitive", principal_dep=get_current_tenant_user))],
)
@handle_db_errors("library.delete_library_primitive_endpoint")
async def delete_library_primitive_endpoint(
    primitive_id: uuid.UUID,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_LIBRARY_MANAGE),
) -> LibraryPrimitiveResponse:
    try:
        async with session.begin():
            await _set_rls_context(session, principal)
            existing = await get_library_primitive(session, primitive_id)
            if existing is not None:
                _reject_lifecycle_map_primitive_access(
                    principal,
                    existing,
                    dev_mode=getattr(get_settings(), "dev_mode", True),
                )

            prim = await soft_delete_library_primitive(session, primitive_id)

    except IntegrityError:
        _log.exception("library.delete_library_primitive_endpoint")
        raise _conflict_error() from None
    except ProgrammingError:
        _log.exception("library.delete_library_primitive_endpoint")
        raise _not_implemented_error() from None
    except SQLAlchemyError:
        _log.exception("delete_library_primitive_endpoint: SQLAlchemyError")
        raise _unavailable_error() from None
    if prim is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Primitive {primitive_id} not found",
        )
    return LibraryPrimitiveResponse.model_validate(prim)


@router.post(
    "/{primitive_id}/restore",
    dependencies=[Depends(audited("library_primitive_restored", "library_primitive", principal_dep=get_current_tenant_user))],
)
@handle_db_errors("library.restore_library_primitive_endpoint")
async def restore_library_primitive_endpoint(
    primitive_id: uuid.UUID,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_LIBRARY_MANAGE),
) -> LibraryPrimitiveResponse:
    try:
        async with session.begin():
            await _set_rls_context(session, principal)
            existing = await get_library_primitive(session, primitive_id, include_deleted=True)
            if existing is not None:
                _reject_lifecycle_map_primitive_access(
                    principal,
                    existing,
                    dev_mode=getattr(get_settings(), "dev_mode", True),
                )
                await enforce_library_primitive_secret_use(
                    session,
                    actor=actor_from_principal(principal),
                    org_id=principal.organisation_id,
                    resource_id=primitive_id,
                    incoming_content=existing.content_json,
                    stored_content=existing.content_json,
                    operation="library.restore_primitive",
                    always_required_reason="restore_requires_secret_use",
                )
            prim = await restore_library_primitive(session, primitive_id)
    except ProgrammingError:
        _log.exception("library.restore_library_primitive_endpoint")
        raise _not_implemented_error() from None
    except SQLAlchemyError:
        _log.exception("restore_library_primitive_endpoint: SQLAlchemyError")
        raise _unavailable_error() from None
    if prim is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Primitive {primitive_id} not found or not deleted",
        )
    return LibraryPrimitiveResponse.model_validate(prim)


# ---------------------------------------------------------------------------
# Copy-to-adapt
# ---------------------------------------------------------------------------


@router.post(
    "/{primitive_id}/adapt",
    dependencies=[Depends(audited("library_primitive_adapted", "library_primitive", principal_dep=get_current_tenant_user))],
)
@handle_db_errors("library.copy_to_adapt_endpoint")
async def copy_to_adapt_endpoint(
    primitive_id: uuid.UUID,
    req: CopyToAdaptRequest,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission("library.copy"),
) -> LibraryPrimitiveResponse:
    try:
        # #1793: validate target_team_id (org existence + membership) in its own
        # short transaction BEFORE copy_to_adapt opens its own org txn.
        async with session.begin():
            await validate_owner_team_for_create(session, principal, req.target_team_id)
            existing = await get_library_primitive(session, primitive_id)
            if existing is not None:
                _reject_lifecycle_map_primitive_access(
                    principal,
                    existing,
                    dev_mode=getattr(get_settings(), "dev_mode", True),
                )
                # FAR-1784 import guard: never import a cloud-coupled
                # integration into the workspace while air-gap mode is on. A
                # connector type outside the curated capable set (including one
                # that declares no connector_type) cannot prove it runs
                # in-perimeter, so the copy is refused rather than silently
                # imported. ``copy_to_adapt`` below resolves the same row.
                air_gap_refusal = air_gap_integration_import_refusal(existing)
                if air_gap_refusal is not None:
                    raise HTTPException(
                        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                        detail=air_gap_refusal,
                    )

        async with session.begin():
            await _set_rls_context(session, principal)
            source_primitive = await get_library_primitive(session, primitive_id)
            if source_primitive is not None:
                await enforce_library_primitive_secret_use(
                    session,
                    actor=actor_from_principal(principal),
                    org_id=principal.organisation_id,
                    resource_id=None,
                    incoming_content=source_primitive.content_json,
                    stored_content=None,
                    operation="library.copy_to_adapt",
                    copy_or_import=True,
                )
        result = await copy_to_adapt(
            session,
            principal.organisation_id,
            primitive_id,
            target_team_id=req.target_team_id,
            created_by=principal.account_id,
            org_role=principal.org_role,
            via_mcp=False,
        )
        async with session.begin():
            await _set_rls_context(session, principal)
            await record_library_primitive_stamps(
                session,
                org_id=principal.organisation_id,
                resource_id=result.id,
                content=result.content_json,
            )
    except AirGapIntegrationImportError as exc:
        # Raised by the service guard when a built-in integration (no DB row, so
        # the pre-transaction check above cannot see it) is imported in air-gap
        # mode. The REST route must still answer a clear 4xx.
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from None
    except BuiltinPrimitiveReadOnlyError:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Built-in primitives may only be adapted via the browser UI, not via MCP.",
        ) from None
    except LookupError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Primitive {primitive_id} not found",
        ) from None
    except IntegrityError:
        _log.exception("library.copy_to_adapt_endpoint")
        raise _conflict_error() from None
    except ProgrammingError:
        _log.exception("library.copy_to_adapt_endpoint")
        raise _not_implemented_error() from None
    except SQLAlchemyError:
        _log.exception("copy_to_adapt_endpoint: SQLAlchemyError")
        raise _unavailable_error() from None
    return LibraryPrimitiveResponse.model_validate(result)


# ---------------------------------------------------------------------------
# Workflow export
# ---------------------------------------------------------------------------


# FAR-1472 audit-coverage exemption (audit_coverage_baseline.txt): read-only
# POST - serialises the pipeline to a downloadable bundle and returns it; the
# export path only runs SELECTs (core.workflow_import_export.export_pipeline_bundle).
@router.post("/export/{pipeline_id}")
@handle_db_errors("library.export_pipeline_endpoint")
async def export_pipeline_endpoint(
    pipeline_id: uuid.UUID,
    format: str = Query("v1", pattern="^(v1|v2)$"),
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_LIBRARY_MANAGE),
) -> Response:
    try:
        async with session.begin():
            await _set_rls_context(session, principal)
            pipeline = await get_pipeline(session, pipeline_id, organisation_id=principal.organisation_id)
            if pipeline is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Pipeline {pipeline_id} not found",
                )
            if format == "v2":
                yaml_str = await export_pipeline_bundle_v2(session, pipeline_id)
            else:
                bundle_bytes = await export_pipeline_bundle(session, pipeline_id)
    except IntegrityError:
        _log.exception("library.export_pipeline_endpoint")
        raise _conflict_error() from None
    except ProgrammingError:
        _log.exception("library.export_pipeline_endpoint")
        raise _not_implemented_error() from None
    except SQLAlchemyError:
        _log.exception("export_pipeline_endpoint: SQLAlchemyError")
        raise _unavailable_error() from None
    safe_name = "".join(c if c.isalnum() or c in "-_." else "_" for c in pipeline.name)
    if format == "v2":
        return Response(
            content=yaml_str,
            media_type="application/x-yaml",
            headers={
                "Content-Disposition": f'attachment; filename="{safe_name}.modulo.yaml"',
            },
        )
    return Response(
        content=bundle_bytes,
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{safe_name}.modulo.zip"',
        },
    )


# ---------------------------------------------------------------------------
# Workflow import — step 1: analyse bundle
# ---------------------------------------------------------------------------


async def _analyse_bundle(
    session: AsyncSession,
    principal: TenantPrincipal,
    bundle: dict[str, Any],
) -> ImportBundleResponse:
    """Shared analysis logic — validates a bundle and returns resolution state."""
    bundle = copy.deepcopy(bundle)  # avoid mutating caller's dict
    try:
        resolution = await _resolve_import_bundle(session, principal, bundle)
    except IntegrityError:
        _log.exception("library._analyse_bundle")
        raise _conflict_error() from None
    except ProgrammingError:
        _log.warning("_analyse_bundle: ProgrammingError — missing DB table or migration", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_FEATURE_NOT_AVAILABLE,
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, "library._analyse_bundle")
        _log.warning("_analyse_bundle: SQLAlchemyError — database connection failure", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database connection failed. Please try again later.",
        ) from None

    return ImportBundleResponse(
        warnings=resolution.warnings,
        pipeline_name=resolution.pipeline_name,
        bundle_json=json.dumps(bundle, default=str),
        resolved_schemas=resolution.resolved_schemas,
        resolved_connectors=resolution.resolved_connectors,
        resolved_model_backends=resolution.resolved_model_backends,
        name_conflicts=resolution.name_conflicts,
        available_teams=resolution.available_teams,
    )


async def _resolve_import_bundle(
    session: AsyncSession,
    principal: TenantPrincipal,
    bundle: dict[str, Any],
) -> _BundleResolution:
    """Resolve every reference in the bundle inside one RLS-scoped transaction."""
    warnings: list[str] = []
    resolved_schemas: list[dict[str, Any]] = []
    resolved_connectors: list[dict[str, Any]] = []
    resolved_model_backends_list: list[dict[str, Any]] = []
    name_conflicts: list[dict[str, str]] = []

    async with session.begin():
        await _set_rls_context(session, principal)

        pipeline_info = bundle.get("pipeline", {})
        pipeline_name = pipeline_info.get("name", "Unnamed Pipeline")
        await _resolve_pipeline_name_conflict(
            session,
            principal,
            pipeline_name,
            name_conflicts,
            warnings,
        )

        await _resolve_bundle_schemas(
            session,
            principal,
            bundle,
            resolved_schemas,
            warnings,
        )

        connector_instance_map = await _resolve_bundle_connectors(
            session,
            principal,
            bundle,
            resolved_connectors,
            warnings,
        )

        mb_id_by_name = await _resolve_bundle_model_backends(
            session,
            principal,
            bundle,
            resolved_model_backends_list,
            warnings,
        )

        _warn_duplicate_agent_names(bundle, warnings)
        await _resolve_existing_agent_conflicts(
            session,
            principal,
            bundle,
            name_conflicts,
            warnings,
        )
        _bind_connector_instances_to_graph(pipeline_info, connector_instance_map)
        _bind_model_backends_to_agents(bundle, mb_id_by_name)

        teams = await _fetch_available_teams(session, principal)

    available_teams = [{"id": str(t.id), "name": t.name} for t in teams]

    return _BundleResolution(
        pipeline_name=pipeline_name,
        warnings=warnings,
        resolved_schemas=resolved_schemas,
        resolved_connectors=resolved_connectors,
        resolved_model_backends=resolved_model_backends_list,
        name_conflicts=name_conflicts,
        available_teams=available_teams,
    )


async def _fetch_available_teams(
    session: AsyncSession,
    principal: TenantPrincipal,
) -> list[Team]:
    """Return the org's non-deleted teams for the import team picker."""
    teams_result = await session.execute(
        select(Team).where(
            Team.organisation_id == principal.organisation_id,
            Team.deleted_at.is_(None),
        )
    )
    return list(teams_result.scalars())


async def _resolve_pipeline_name_conflict(
    session: AsyncSession,
    principal: TenantPrincipal,
    pipeline_name: str,
    name_conflicts: list[dict[str, str]],
    warnings: list[str],
) -> None:
    """Warn when the bundle's pipeline name already exists in the org."""
    existing_pipeline_names = await get_existing_pipeline_names(session, principal.organisation_id)
    if pipeline_name in existing_pipeline_names:
        suggested = suggest_import_name(existing_pipeline_names, pipeline_name)
        name_conflicts.append(
            {
                "type": "pipeline",
                "original": pipeline_name,
                "suggested": suggested,
            }
        )
        warnings.append(f"Pipeline '{pipeline_name}' already exists. Suggested: '{suggested}'.")


async def _resolve_bundle_schemas(
    session: AsyncSession,
    principal: TenantPrincipal,
    bundle: dict[str, Any],
    resolved_schemas: list[dict[str, Any]],
    warnings: list[str],
) -> None:
    """Resolve every schema in the bundle, stamping resolved ids onto the bundle."""
    for schema in bundle.get("schemas", []):
        result = await resolve_schema(session, principal.organisation_id, schema)
        resolved_schemas.append(result)
        if result.get("schema_id"):
            schema["_resolved_id"] = result["schema_id"]
            schema["_resolved_version"] = result["version"]
        if result.get("warning"):
            warnings.append(result["warning"])


async def _resolve_bundle_connectors(
    session: AsyncSession,
    principal: TenantPrincipal,
    bundle: dict[str, Any],
    resolved_connectors: list[dict[str, Any]],
    warnings: list[str],
) -> dict[str, str]:
    """Resolve the distinct connector types referenced by bundle agents."""
    seen_connector_types: set[str] = set()
    connector_instance_map: dict[str, str] = {}
    for agent in bundle.get("agents", []):
        for ref in agent.get("connector_type_refs", []):
            ctid = connector_ref_type_id(ref)
            if ctid and ctid not in seen_connector_types:
                seen_connector_types.add(ctid)
                result = await resolve_connector_type(session, principal.organisation_id, ctid)
                resolved_connectors.append(result)
                if result.get("instance_id"):
                    connector_instance_map[ctid] = result["instance_id"]
                if result.get("warning"):
                    warnings.append(result["warning"])
    return connector_instance_map


async def _resolve_bundle_model_backends(
    session: AsyncSession,
    principal: TenantPrincipal,
    bundle: dict[str, Any],
    resolved_model_backends: list[dict[str, Any]],
    warnings: list[str],
) -> dict[str, str]:
    """Resolve every model backend in the bundle, mapping name -> backend id."""
    for mb in bundle.get("model_backends", []):
        result = await resolve_model_backend(session, principal.organisation_id, mb)
        resolved_model_backends.append(result)
        if result.get("model_backend_id"):
            mb["_resolved_model_backend_id"] = result["model_backend_id"]
        if result.get("warning"):
            warnings.append(result["warning"])

    mb_id_by_name: dict[str, str] = {}
    for mb in bundle.get("model_backends", []):
        rid = mb.get("_resolved_model_backend_id")
        if rid:
            mb_id_by_name[mb.get("name", "")] = rid
    return mb_id_by_name


def _warn_duplicate_agent_names(bundle: dict[str, Any], warnings: list[str]) -> None:
    """Warn when two agents inside the bundle share the same name."""
    agent_names_in_bundle = [a.get("name", "") for a in bundle.get("agents", [])]
    seen_names: set[str] = set()
    for aname in agent_names_in_bundle:
        if aname and aname in seen_names:
            warnings.append(f"Duplicate agent name '{aname}' found in bundle. Each agent must have a unique name.")
        if aname:
            seen_names.add(aname)


async def _resolve_existing_agent_conflicts(
    session: AsyncSession,
    principal: TenantPrincipal,
    bundle: dict[str, Any],
    name_conflicts: list[dict[str, str]],
    warnings: list[str],
) -> None:
    """Warn when a bundle agent's name collides with an existing org agent."""
    existing_agent_names = await get_existing_agent_names(session, principal.organisation_id)
    for agent in bundle.get("agents", []):
        aname = agent.get("name", "")
        if aname in existing_agent_names:
            suggested = suggest_import_name(existing_agent_names, aname)
            name_conflicts.append(
                {
                    "type": "agent",
                    "original": aname,
                    "suggested": suggested,
                }
            )
            warnings.append(f"Agent '{aname}' already exists. Suggested: '{suggested}'.")


def _bind_connector_instances_to_graph(
    pipeline_info: dict[str, Any],
    connector_instance_map: dict[str, str],
) -> None:
    """Stamp resolved connector instance ids onto graph node bindings."""
    for node in pipeline_info.get("graph_nodes_json", []):
        binding = node.get("connector_binding", {})
        if isinstance(binding, dict):
            ctid = binding.get("connector_type_id", "")
            if ctid and ctid in connector_instance_map:
                binding["instance_id"] = connector_instance_map[ctid]


def _bind_model_backends_to_agents(
    bundle: dict[str, Any],
    mb_id_by_name: dict[str, str],
) -> None:
    """Stamp resolved model backend ids onto bundle agents by name.

    Runner bindings are deliberately NOT stamped here (FAR-592 qa F9): the
    dead ``_resolved_model_backend_id`` write was never read —
    ``_apply_agent_bindings`` resolves each binding through the override map,
    a stamped id when present, or the org backend by name, so a separate
    binding-stamp loop on this path is redundant.
    """
    for agent in bundle.get("agents", []):
        mb_name = agent.get("model_backend_name", "")
        if mb_name and mb_name in mb_id_by_name:
            agent["model_backend_id"] = mb_id_by_name[mb_name]


async def _read_zip_upload(file: UploadFile) -> bytes:
    """Validate and read an uploaded .zip file, enforcing the size limit."""
    name = file.filename or ""
    if not name.lower().endswith(".zip"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Only .zip or .modulo.zip files are accepted",
        )
    if file.size and file.size > _MAX_UPLOAD_SIZE:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail=f"Upload size exceeds maximum of {_MAX_UPLOAD_SIZE // (1024 * 1024)} MB",
        )
    zip_bytes = await file.read()
    if len(zip_bytes) > _MAX_UPLOAD_SIZE:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail=f"Upload size exceeds maximum of {_MAX_UPLOAD_SIZE // (1024 * 1024)} MB",
        )
    return zip_bytes


# FAR-1472 audit-coverage exemption (audit_coverage_baseline.txt): read-only
# POST - parses the uploaded zip and returns the bundle analysis; it persists
# nothing (the actual write happens on /import/confirm, which IS audited).
@router.post("/import/upload-zip")
@handle_db_errors("library.upload_zip_and_analyse_endpoint")
async def upload_zip_and_analyse_endpoint(
    file: UploadFile = File(...),
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_LIBRARY_MANAGE),
) -> ImportBundleResponse:
    """Upload a .modulo.zip file, extract bundle.json, and return analysis.

    Replaces the client-side ZIP parsing for a reliable server-side extraction.
    """
    zip_bytes = await _read_zip_upload(file)
    try:
        bundle = extract_bundle_json_from_zip(zip_bytes)
    except (LookupError, ValueError) as e:
        # ``extract_bundle_json_from_zip`` raises ``ValueError`` for every bad
        # archive (bad ZIP, malformed JSON, oversized decompressed manifest);
        # ``json.JSONDecodeError`` is a ``ValueError`` subclass and is already
        # converted to ``ValueError`` inside, so catching ``ValueError`` here
        # maps each bad-bundle input to a 400 instead of a generic 500.
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        ) from None

    return await _analyse_bundle(session, principal, bundle)


# FAR-1472 audit-coverage exemption (audit_coverage_baseline.txt): read-only
# POST - resolves bundle references and returns warnings/conflicts; it persists
# nothing (the actual write happens on /import/confirm, which IS audited).
@router.post("/import/analyse")
@handle_db_errors("library.analyse_import_bundle_endpoint")
async def analyse_import_bundle_endpoint(
    req: AnalyseBundleRequest,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_LIBRARY_MANAGE),
) -> ImportBundleResponse:
    """Analyse a bundle JSON and return resolution warnings + available teams.

    Accepts raw JSON body with bundle content, or use /import/upload-zip
    to upload a .modulo.zip file directly.
    """
    return await _analyse_bundle(session, principal, req.bundle)


# ---------------------------------------------------------------------------
# Workflow import — step 2: confirm and materialize
# ---------------------------------------------------------------------------


async def _enforce_imported_connector_team_gate(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    owner_team_id: uuid.UUID | None,
    bindings: list[dict[str, Any]],
) -> None:
    """FAR-1515 MAJOR 4: a confirmed import must not bypass the connector gate.

    ``materialize_import`` accepts an ``owner_team_id``, rewires each node's
    ``connector_binding`` to a real org connector, and writes the graph — with
    no team check of its own, so an import could persist a team pipeline
    pinning ANOTHER TEAM's team-private connector, which every graph-save path
    refuses. (An org-visibility connector is shared across the organisation and
    is never refused — FAR-1618.) ``bindings`` are the REWIRED bindings
    materialize just returned (after rewiring, in hand without a second read),
    and this runs INSIDE the import transaction, so the named 409 rolls the
    whole import back rather than leaving half-created entities.

    An empty binding list is a no-op — the gate has nothing to judge.

    The shared predicate lives in ``api/routes/_connector_team_gate``; this
    wrapper exists only so the route handlers keep their call site.
    """
    await enforce_connector_team_gate(
        session,
        org_id=org_id,
        owner_team_id=owner_team_id,
        bindings=bindings,
    )


@router.post(
    "/import/confirm",
    dependencies=[Depends(audited("library_import_confirmed", "pipeline", principal_dep=get_current_tenant_user))],
)
@handle_db_errors("library.confirm_import_endpoint")
async def confirm_import_endpoint(
    req: ImportConfirmRequest,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_LIBRARY_MANAGE),
) -> dict[str, Any]:
    """Confirm and execute the import.

    Parses the bundle, resolves all references, and creates real database
    entities: Schema/SchemaVersion, Agent, Pipeline, PipelineEdge, and a
    LibraryPrimitive for the workflow.
    """
    try:
        bundle = json.loads(req.bundle_json)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid bundle JSON",
        ) from None

    try:
        async with session.begin():
            await _set_rls_context(session, principal)
            await validate_owner_team_for_create(session, principal, req.owner_team_id)
            result = await materialize_import(
                session,
                org_id=principal.organisation_id,
                created_by=principal.account_id,
                bundle=bundle,
                owner_team_id=req.owner_team_id,
                pipeline_name_override=req.pipeline_name_override,
                model_backend_overrides=req.model_backend_overrides,
                schema_id_overrides=req.schema_overrides,
                schema_version_overrides=req.schema_version_overrides,
                connector_instance_overrides=req.connector_overrides,
                secret_use_allowed=_secret_use_allowed(principal),
                secret_use_actor=actor_from_principal(principal),
            )
            # FAR-1515 MAJOR 4: the import rewires and writes the graph with
            # the import's owner team — gate the REWIRED bindings materialize
            # just returned the same way every graph-save path does, inside
            # the same transaction.
            await _enforce_imported_connector_team_gate(
                session,
                org_id=principal.organisation_id,
                owner_team_id=req.owner_team_id,
                bindings=list(result.get("connector_bindings") or []),
            )
    except PermissionDenied as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=str(exc),
        ) from None
    except GitContentRefError as exc:
        _log.warning("confirm_import_endpoint: unpinned git-content agent prompt rejected: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from None
    except ValueError as exc:
        # FAR-1846: ``materialize_import`` rejects an invalid bundle with the
        # module's bad-input idiom (``ValueError``) — an unsupported format
        # version, or a sandbox-only field (egress_policy / egress_allowlist /
        # read_only / git_credentials / single_pr_per_run) on a non-sandbox
        # node. Without this arm the shared ``handle_db_errors`` backstop maps
        # the uncaught ValueError to a generic 500, hiding which node/field the
        # caller must repair. ``GitContentRefError`` (a ValueError subclass)
        # has its own arm above. ``pydantic.ValidationError`` is also a
        # ValueError but keeps its established mapping in the shared backstop.
        if isinstance(exc, ValidationError):
            raise
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from None
    except IntegrityError:
        _log.exception("library.confirm_import_endpoint")
        raise _conflict_error() from None
    except ProgrammingError:
        _log.warning("confirm_import_endpoint: ProgrammingError — missing DB table or migration", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_FEATURE_NOT_AVAILABLE,
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, "library.confirm_import_endpoint")
        _log.warning("confirm_import_endpoint: SQLAlchemyError — database connection failure", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database connection failed. Please try again later.",
        ) from None

    return {
        "status": "imported",
        "pipeline_id": result["pipeline_id"],
        "pipeline_name": result["pipeline_name"],
        "primitive_id": result["primitive_id"],
        "agent_count": result["agent_count"],
        "edge_count": result["edge_count"],
        "schema_count": result["schema_count"],
        "warnings": result.get("warnings", []),
    }


# ---------------------------------------------------------------------------
# Ratings
# ---------------------------------------------------------------------------


# FAR-2682: any-credential read on the same viewer-level ``library.search`` floor
# as the primitive read (the primitive response already carries
# ``average_rating`` / ``review_count`` for the same id). The guard makes an
# unknown or foreign id a 404 (previously a 200 with an empty page), so a
# ratings read can never confirm that a primitive exists in another tenant.
@router.get("/{primitive_id}/ratings")
@handle_db_errors("library.list_ratings_endpoint")
async def list_ratings_endpoint(
    primitive_id: uuid.UUID,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission_any_credential(_CODE_LIBRARY_SEARCH),
) -> RatingListResponse:
    validate_page(page)
    try:
        async with session.begin():
            await _set_rls_context(session, principal)
            await _require_readable_primitive(session, principal, primitive_id)
            result = await list_ratings_for_primitive(
                session,
                primitive_id,
                org_id=principal.organisation_id,
                page=page,
                page_size=page_size,
            )
    except IntegrityError:
        _log.exception("library.list_ratings_endpoint")
        raise _conflict_error() from None
    except ProgrammingError:
        _log.exception("library.list_ratings_endpoint")
        raise _not_implemented_error() from None
    except SQLAlchemyError:
        _log.exception("list_ratings_endpoint: SQLAlchemyError")
        raise _unavailable_error() from None
    return RatingListResponse(
        items=[RatingResponse.model_validate(r) for r in result.items],
        total=result.total,
    )


# FAR-2682: same any-credential pair and viewer-level floor as the ratings list;
# the lifecycle-map and cross-tenant hide is shared through
# ``_require_readable_primitive``.
@router.get("/{primitive_id}/ratings/aggregate")
@handle_db_errors("library.get_rating_aggregate_endpoint")
async def get_rating_aggregate_endpoint(
    primitive_id: uuid.UUID,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission_any_credential(_CODE_LIBRARY_SEARCH),
) -> RatingAggregateResponse:
    try:
        async with session.begin():
            await _set_rls_context(session, principal)
            await _require_readable_primitive(session, principal, primitive_id)
            avg, count = await get_rating_aggregate(session, primitive_id)
    except IntegrityError:
        _log.exception("library.get_rating_aggregate_endpoint")
        raise _conflict_error() from None
    except ProgrammingError:
        _log.exception("library.get_rating_aggregate_endpoint")
        raise _not_implemented_error() from None
    except SQLAlchemyError:
        _log.exception("get_rating_aggregate_endpoint: SQLAlchemyError")
        raise _unavailable_error() from None
    return RatingAggregateResponse(
        average_rating=float(avg) if avg is not None else None,
        review_count=count,
    )


@router.post(
    "/{primitive_id}/ratings",
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(audited("rating_submitted", "rating", principal_dep=get_current_tenant_user))],
)
@handle_db_errors("library.submit_rating_endpoint")
async def submit_rating_endpoint(
    primitive_id: uuid.UUID,
    req: RatingSubmit,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = Depends(get_current_tenant_user),
) -> RatingResponse:
    try:
        async with session.begin():
            await _set_rls_context(session, principal)
            await _require_lifecycle_map_primitive_access(session, principal, primitive_id)
            rating = await submit_rating(
                session,
                org_id=principal.organisation_id,
                primitive_id=primitive_id,
                thumbs_up=req.thumbs_up,
                comment=req.comment,
                account_id=principal.account_id,
            )
            await update_primitive_ratings_aggregate(session, primitive_id)
    except SelfRatingError as e:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e)) from e
    except DuplicateRatingError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e)) from e
    except RatingCooldownError as e:
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail=str(e)) from e
    except CopyToAdaptError as e:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e)) from e
    except IntegrityError as e:
        _log.exception("library.submit_rating_endpoint")
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=MSG_RESOURCE_ALREADY_EXISTS,
        ) from e
    except ProgrammingError:
        _log.exception("library.submit_rating_endpoint")
        raise _not_implemented_error() from None
    except SQLAlchemyError:
        _log.exception("submit_rating_endpoint: SQLAlchemyError")
        raise _unavailable_error() from None
    return RatingResponse.model_validate(rating)


@router.post(
    "/{primitive_id}/ratings/abuse",
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(audited("abuse_report_submitted", "abuse_report", principal_dep=get_current_tenant_user))],
)
@handle_db_errors("library.submit_abuse_report_endpoint")
async def submit_abuse_report_endpoint(
    primitive_id: uuid.UUID,
    req: AbuseReportSubmit,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = Depends(get_current_tenant_user),
) -> AbuseReportResponse:
    try:
        async with session.begin():
            await _set_rls_context(session, principal)
            await _require_lifecycle_map_primitive_access(session, principal, primitive_id)
            report = await submit_abuse_report(
                session,
                org_id=principal.organisation_id,
                primitive_id=primitive_id,
                rating_id=req.rating_id,
                reporter_account_id=principal.account_id,
                reason=req.reason,
            )
    except IntegrityError:
        _log.exception("library.submit_abuse_report_endpoint")
        raise _conflict_error() from None
    except ProgrammingError:
        _log.exception("library.submit_abuse_report_endpoint")
        raise _not_implemented_error() from None
    except SQLAlchemyError:
        _log.exception("submit_abuse_report_endpoint: SQLAlchemyError")
        raise _unavailable_error() from None
    return AbuseReportResponse.model_validate(report)


# ---------------------------------------------------------------------------
# Abuse-report moderation queue (FAR-1753)
#
# A report is FILED by any org member (POST /{primitive_id}/ratings/abuse)
# and TRIAGED here by library managers. Resolving a report RECORDS A DECISION
# on the report row — it never touches the reported rating itself.
# ---------------------------------------------------------------------------


@router.get("/admin/abuse-reports")
@handle_db_errors(_CODE_LIBRARY_LIST_ABUSE_REPORTS)
async def list_abuse_reports_endpoint(
    status_filter: Literal["pending", "reviewed", "dismissed"] | None = Query(default=None, alias="status"),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_LIBRARY_MANAGE),
) -> AbuseReportQueueResponse:
    """List this organisation's abuse-report queue, newest first.

    Read-only triage view: optionally narrowed with ``?status=pending`` (the
    default queue), ``reviewed`` or ``dismissed``. Org-scoped by the caller's
    ``organisation_id``; reporting a decision on a row is done via the resolve
    endpoint, not here.
    """
    validate_page(page)
    try:
        async with session.begin():
            await _set_rls_context(session, principal)
            result = await list_abuse_reports(
                session,
                principal.organisation_id,
                status_filter=status_filter,
                page=page,
                page_size=page_size,
            )
    except IntegrityError:
        _log.exception(_CODE_LIBRARY_LIST_ABUSE_REPORTS)
        raise _conflict_error() from None
    except ProgrammingError:
        _log.exception(_CODE_LIBRARY_LIST_ABUSE_REPORTS)
        raise _not_implemented_error() from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, _CODE_LIBRARY_LIST_ABUSE_REPORTS)
        _log.exception("list_abuse_reports_endpoint: SQLAlchemyError")
        raise _unavailable_error() from None
    return AbuseReportQueueResponse(
        items=[AbuseReportQueueItem.model_validate(report) for report in result.items],
        total=result.total,
    )


@router.post(
    "/admin/abuse-reports/{report_id}/resolve",
    dependencies=[Depends(audited("abuse_report_reviewed", "abuse_report", principal_dep=get_current_tenant_user))],
)
@handle_db_errors(_CODE_LIBRARY_REVIEW_ABUSE_REPORT)
async def review_abuse_report_endpoint(
    report_id: uuid.UUID,
    req: AbuseReportResolveRequest,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_LIBRARY_MANAGE),
) -> AbuseReportQueueItem:
    """Record a moderation decision on one abuse report.

    Sets ``status`` to ``reviewed`` (report upheld) or ``dismissed`` (report
    rejected) and stamps ``reviewed_at`` and ``reviewer_account_id`` from the
    authenticated principal.

    **Resolving a report RECORDS A DECISION — it does NOT remove the rating.**
    Only the report row changes; the flagged rating stays published, because
    there is no rating-delete path in the product and adding one is a
    separate product decision.

    A report belonging to another organisation is invisible here (explicit
    ``org_id`` predicate + RLS), so it answers 404 rather than leaking its
    existence.
    """
    try:
        async with session.begin():
            await _set_rls_context(session, principal)
            report = await review_abuse_report(
                session,
                report_id,
                org_id=principal.organisation_id,
                new_status=req.status,
                reviewer_account_id=principal.account_id,
            )
    except IntegrityError:
        _log.exception(_CODE_LIBRARY_REVIEW_ABUSE_REPORT)
        raise _conflict_error() from None
    except ProgrammingError:
        _log.exception(_CODE_LIBRARY_REVIEW_ABUSE_REPORT)
        raise _not_implemented_error() from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, _CODE_LIBRARY_REVIEW_ABUSE_REPORT)
        _log.exception("review_abuse_report_endpoint: SQLAlchemyError")
        raise _unavailable_error() from None
    if report is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Abuse report not found",
        )
    return AbuseReportQueueItem.model_validate(report)


# ---------------------------------------------------------------------------
# Create pipeline from template
# ---------------------------------------------------------------------------


def _template_graph_section(
    content: dict[str, Any],
    key: str,
) -> list[dict[str, Any]] | None:
    """Read one graph section as a list, or ``None`` when the key is absent.

    A present-but-non-list section is malformed: raise a 400 rather than
    silently coercing it to an empty list. The coercion installed an EMPTY
    pipeline (``graph_nodes``) or dropped declared edges (``edges``) instead of
    rejecting the bad input, which is a client error, not a usable graph.
    """
    if key not in content:
        return None
    value = content[key]
    if not isinstance(value, list):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Primitive graph section '{key}' must be a list",
        )
    return value


def _template_graph_parts(
    content: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Return (graph_nodes, agents, edges) from an instantiable content blob.

    A ``pipeline_template`` stores its graph under ``graph_nodes`` with
    ``agent_index`` references into ``agents``. A ``workflow`` stores the same
    graph under ``nodes`` instead (its ``agent`` slots name sibling primitive
    slugs), so reading the workflow shape here is what lets both primitive
    types install through the ONE shared build path rather than a second
    builder. A section that is absent reads as empty; a present-but-non-list
    section raises 400 (see :func:`_template_graph_section`).
    """
    graph_nodes = _template_graph_section(content, "graph_nodes")
    if graph_nodes is None:
        graph_nodes = _template_graph_section(content, "nodes") or []
    return (
        graph_nodes,
        _template_graph_section(content, "agents") or [],
        _template_graph_section(content, "edges") or [],
    )


def _build_pipeline_from_template(
    primitive: Any,
    name_override: str | None,
    description_override: str | None,
) -> tuple[Any, str | None, list[dict[str, Any]], list[dict[str, Any]], int, int]:
    """Extract pipeline structure from a library primitive's content_json.

    Reads both the ``pipeline_template`` (``graph_nodes``) and the ``workflow``
    (``nodes``) graph shapes through :func:`_template_graph_parts`.

    Returns (name, description, graph_nodes, edges, agent_count, edge_count).
    """
    content = primitive.content_json
    raw_graph_nodes, agents, edges = _template_graph_parts(content)
    # FAR-1666: a template install cannot carry the template's declared policy
    # gates (checks/gates are not cloned), so strip the blocks before they can be
    # persisted as INERT declarations — with a loud, recorded warning.
    graph_nodes, dropped_policy_gates = strip_declared_policy_gates(raw_graph_nodes)
    if dropped_policy_gates:
        _log.warning(
            "policy_gate declaration(s) stripped when installing pipeline template %s: %s",
            _sanitise_log_value(getattr(primitive, "id", "?")),
            "; ".join(dropped_policy_gates),
        )

    name = name_override or getattr(primitive, "name", "Pipeline from Template")
    description = description_override or getattr(primitive, "description", None)

    # Build a map from template string IDs to stable UUIDs so PipelineEdge
    # foreign keys (Uuid columns) don't crash on human-readable IDs.
    node_id_map = _build_template_node_id_map(graph_nodes)

    pipeline_nodes = _convert_template_nodes(graph_nodes, agents, node_id_map)
    pipeline_edges = _convert_template_edges(edges, node_id_map)

    # A pipeline_template declares its agents in ``agents``; a workflow names
    # them inline on each node (``agent`` slug -> ``template_agent``). Counting
    # only ``len(agents)`` reported 0 for a workflow that carries an agent, so
    # fall back to the agent slots actually installed.
    agent_count = len(agents) if agents else sum(1 for node in pipeline_nodes if node.get("template_agent"))
    return name, description, pipeline_nodes, pipeline_edges, agent_count, len(edges)


async def _resolve_agent_id_for_slug(
    session: AsyncSession,
    org_id: uuid.UUID,
    slug: str,
) -> uuid.UUID | None:
    """Resolve a library agent slug to a single real agent in ``org_id``.

    The slug names an ``agent`` library primitive (for example
    ``spec-implementer``). A copy of that primitive materialised into the org
    keeps the primitive's ``name`` but carries no slug of its own, so the only
    stable link from the slug to a real agent is primitive-name -> agent-name.

    Resolution is deliberately strict: an agent is returned ONLY when exactly
    one org agent carries that name. Zero matches (a fresh org that has not
    installed the agent yet) and ambiguous matches both return ``None`` — the
    editor's picker and run pre-check are the fallback for those cases. Never
    guess by picking the first name match.

    The slug lookup is clamped to the caller's organisation with
    ``explicit_org_filter``: the positional ``org_id`` only sets the RLS
    context, so on an RLS-bypassing session it would constrain nothing and a
    same-slug primitive from another org could resolve. The sibling install and
    upgrade paths clamp the same way (``install.py`` / ``upgrade.py``).
    """
    primitive = await get_primitive_by_slug(session, org_id, "agent", slug, explicit_org_filter=org_id)
    if primitive is None:
        return None
    primitive_name = getattr(primitive, "name", None)
    if not isinstance(primitive_name, str) or not primitive_name:
        return None
    matches = await list_agents_by_name(session, org_id=org_id, name=primitive_name)
    if len(matches) != 1:
        return None
    return matches[0].id


async def _bind_template_agent_slugs(
    session: AsyncSession,
    org_id: uuid.UUID,
    pipeline_nodes: list[dict[str, Any]],
    *,
    account_id: uuid.UUID,
    secret_use_allowed: bool = False,
    secret_use_actor: SecretUseActor | None = None,
    model_backend_id: uuid.UUID | None = None,
    caller_team_id: uuid.UUID | None = None,
) -> int:
    """Set ``agent_id`` on nodes whose sibling-agent slug resolves unambiguously.

    FAR-2872: a workflow created from the Simplest Workflow names its agent by
    the sibling primitive's slug (``template_agent = {"slug": ...}``) and the
    install path left the node without an ``agent_id`` — so the pipeline could
    not be saved or run. When the slug resolves to exactly one real agent in
    the org, bind that agent (and therefore its model backend) onto the node so
    the pipeline is immediately runnable.

    FAR-2891: a FRESH org has no such agent, so when resolution finds none the
    companion agent is materialised from the library agent primitive the slug
    names (see :func:`_materialise_template_agent`) and bound. Materialisation
    needs a model backend: exactly one is used automatically, and zero or
    several are a structured 422 rather than a silent guess. An ambiguous
    same-name agent is never duplicated and never guessed — the node is left
    unbound for the editor's picker.

    Returns the number of nodes bound.
    """
    resolved_by_slug: dict[str, uuid.UUID | None] = {}
    bound = 0
    for node in pipeline_nodes:
        if node.get("agent_id"):
            continue
        template_agent = node.get("template_agent")
        if not isinstance(template_agent, dict):
            continue
        slug = template_agent.get("slug")
        if not isinstance(slug, str) or not slug:
            continue
        if slug not in resolved_by_slug:
            agent_id = await _resolve_agent_id_for_slug(session, org_id, slug)
            if agent_id is None:
                # No unambiguous same-name agent: materialise the primitive's
                # companion agent for this org (FAR-2891). The resolver above
                # deliberately stays strict; this re-reads the primitive only
                # on the path that needs its content.
                agent_id = await _materialise_template_agent(
                    session,
                    org_id=org_id,
                    account_id=account_id,
                    slug=slug,
                    secret_use_allowed=secret_use_allowed,
                    secret_use_actor=secret_use_actor,
                    model_backend_id=model_backend_id,
                    caller_team_id=caller_team_id,
                )
            resolved_by_slug[slug] = agent_id
        agent_id = resolved_by_slug[slug]
        if agent_id is not None:
            node["agent_id"] = str(agent_id)
            bound += 1
    return bound


# FAR-2891: RFC 9457 ``code`` values for the model-backend prerequisite of a
# workflow's companion agent. Clients branch on the code, never on the prose.
_CODE_MODEL_BACKEND_REQUIRED = "model_backend_required"
_CODE_MODEL_BACKEND_CHOICE_REQUIRED = "model_backend_choice_required"
_CODE_TEMPLATE_AGENT_INVALID = "template_agent_invalid"
_CODE_MODEL_BACKEND_NOT_FOUND = "model_backend_not_found"
_CODE_MODEL_BACKEND_INACTIVE = "model_backend_inactive"
_CODE_MODEL_BACKEND_UNUSABLE = "model_backend_unusable"
# The page an operator uses to configure a model backend. Named in the refusal
# so the message is actionable without reading the API docs.
_TEMPLATE_MODEL_BACKENDS_PATH = "/admin/model-backends"


def _model_backend_selection_error(code: str, detail: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        detail={"error": code, "detail": detail},
    )


def _enforce_selected_model_backend_team(
    backend: ModelBackend,
    pipeline_owner_team_id: uuid.UUID | None,
) -> None:
    if not model_backend_team_mismatch(backend.visibility, backend.owner_team_id, pipeline_owner_team_id):
        return
    raise HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail=model_backend_team_mismatch_detail(
            [
                ModelBackendTeamMismatch(
                    model_backend_id=backend.id,
                    model_backend_name=backend.name,
                    model_backend_owner_team_id=backend.owner_team_id,
                    pipeline_owner_team_id=pipeline_owner_team_id,
                )
            ]
        ),
    )


def _model_backend_eligibility_error(
    backend: ModelBackend,
    *,
    org_id: uuid.UUID,
    caller_team_id: uuid.UUID | None,
) -> HTTPException | None:
    team_hidden = team_boundary_blocked(caller_team_id, backend.owner_team_id)
    if backend.organisation_id != org_id or team_hidden:
        return _model_backend_selection_error(
            _CODE_MODEL_BACKEND_NOT_FOUND,
            "The selected model backend was not found in this organisation; choose an active model backend.",
        )
    if backend.status != "active":
        return _model_backend_selection_error(
            _CODE_MODEL_BACKEND_INACTIVE,
            "The selected model backend is not active; choose an active model backend.",
        )
    if backend.tier == "in_dev" or not backend.credentials_ciphertext:
        return _model_backend_selection_error(
            _CODE_MODEL_BACKEND_UNUSABLE,
            "The selected model backend is not usable; choose an active model backend with credentials.",
        )
    return None


async def _validate_selected_model_backend(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    model_backend_id: uuid.UUID,
    caller_team_id: uuid.UUID | None,
    enforce_pipeline_team: bool = False,
    target_pipeline_owner_team_id: uuid.UUID | None = None,
) -> ModelBackend:
    backend = await get_model_backend(session, model_backend_id)
    if backend is None:
        raise _model_backend_selection_error(
            _CODE_MODEL_BACKEND_NOT_FOUND,
            "The selected model backend was not found in this organisation; choose an active model backend.",
        )
    refusal = _model_backend_eligibility_error(backend, org_id=org_id, caller_team_id=caller_team_id)
    if refusal is not None:
        raise refusal
    if enforce_pipeline_team:
        _enforce_selected_model_backend_team(backend, target_pipeline_owner_team_id)
    return backend


def _template_agent_declared_backend(value: Any) -> uuid.UUID | None:
    """Read a primitive-declared ``model_backend_id``, or ``None`` if unusable.

    A primitive may already name an org-local backend. It is honoured when it
    is a UUID (or a UUID string); anything else is ignored so the caller falls
    back to the zero/one/several resolution rather than failing on malformed
    library content.
    """
    if isinstance(value, uuid.UUID):
        return value
    if isinstance(value, str) and value:
        try:
            return uuid.UUID(value)
        except ValueError:
            return None
    return None


async def _declared_template_agent_model_backend(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    declared_model_backend_id: uuid.UUID,
    caller_team_id: uuid.UUID | None,
    enforce_pipeline_team: bool,
    target_pipeline_owner_team_id: uuid.UUID | None,
) -> uuid.UUID | None:
    declared = await get_model_backend(session, declared_model_backend_id)
    if declared is None:
        return None
    refusal = _model_backend_eligibility_error(declared, org_id=org_id, caller_team_id=caller_team_id)
    team_mismatch = enforce_pipeline_team and model_backend_team_mismatch(
        declared.visibility,
        declared.owner_team_id,
        target_pipeline_owner_team_id,
    )
    if refusal is not None or team_mismatch:
        return None
    return declared.id


def _template_agent_backend_suitable(
    candidate: ModelBackend,
    *,
    org_id: uuid.UUID,
    caller_team_id: uuid.UUID | None,
    enforce_pipeline_team: bool,
    target_pipeline_owner_team_id: uuid.UUID | None,
) -> bool:
    if _model_backend_eligibility_error(candidate, org_id=org_id, caller_team_id=caller_team_id) is not None:
        return False
    return not (
        enforce_pipeline_team
        and model_backend_team_mismatch(
            candidate.visibility,
            candidate.owner_team_id,
            target_pipeline_owner_team_id,
        )
    )


def _template_agent_backends_on_page(
    items: list[ModelBackend],
    *,
    org_id: uuid.UUID,
    caller_team_id: uuid.UUID | None,
    enforce_pipeline_team: bool,
    target_pipeline_owner_team_id: uuid.UUID | None,
    limit: int,
) -> list[ModelBackend]:
    suitable: list[ModelBackend] = []
    for candidate in items:
        if _template_agent_backend_suitable(
            candidate,
            org_id=org_id,
            caller_team_id=caller_team_id,
            enforce_pipeline_team=enforce_pipeline_team,
            target_pipeline_owner_team_id=target_pipeline_owner_team_id,
        ):
            suitable.append(candidate)
            if len(suitable) >= limit:
                break
    return suitable


async def _collect_suitable_template_agent_backends(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    caller_team_id: uuid.UUID | None,
    enforce_pipeline_team: bool,
    target_pipeline_owner_team_id: uuid.UUID | None,
) -> tuple[list[ModelBackend], ModelBackend | None]:
    suitable: list[ModelBackend] = []
    first_candidate: ModelBackend | None = None
    page = 1
    while True:
        backends = await list_model_backends(session, org_id=org_id, page=page, page_size=100, team_id=caller_team_id)
        if first_candidate is None and backends.items:
            first_candidate = backends.items[0]
        suitable.extend(
            _template_agent_backends_on_page(
                backends.items,
                org_id=org_id,
                caller_team_id=caller_team_id,
                enforce_pipeline_team=enforce_pipeline_team,
                target_pipeline_owner_team_id=target_pipeline_owner_team_id,
                limit=2 - len(suitable),
            )
        )
        if len(suitable) > 1 or not backends.has_more or not backends.items:
            break
        page += 1
    return suitable, first_candidate


def _raise_template_agent_backend_required(
    first_candidate: ModelBackend | None,
    *,
    org_id: uuid.UUID,
    caller_team_id: uuid.UUID | None,
    enforce_pipeline_team: bool,
    target_pipeline_owner_team_id: uuid.UUID | None,
) -> NoReturn:
    if first_candidate is not None:
        refusal = _model_backend_eligibility_error(first_candidate, org_id=org_id, caller_team_id=caller_team_id)
        if refusal is not None:
            raise refusal
        if enforce_pipeline_team:
            _enforce_selected_model_backend_team(first_candidate, target_pipeline_owner_team_id)
    raise HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        detail={
            "error": _CODE_MODEL_BACKEND_REQUIRED,
            "detail": (f"This workflow needs an agent, and a new agent needs a model backend. Add a model backend at {_TEMPLATE_MODEL_BACKENDS_PATH}, then create the pipeline again."),
        },
    )


async def _select_template_agent_model_backend(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    primitive_name: str,
    declared_model_backend_id: uuid.UUID | None = None,
    preferred_model_backend_id: uuid.UUID | None = None,
    caller_team_id: uuid.UUID | None = None,
    enforce_pipeline_team: bool = False,
    target_pipeline_owner_team_id: uuid.UUID | None = None,
) -> uuid.UUID:
    """Choose the model backend a materialised companion agent will use.

    A backend the primitive itself declares is honoured when it is one of this
    org's usable (non-``in_dev``) backends. Otherwise it never guesses: exactly
    one configured backend is used; zero is a 422 naming the Model Backends
    page as the setup step, and several is a 422 asking the operator to choose
    (the workflow's agent declares no usable backend, and
    :mod:`farna.db.models.model_backend` has no "default" marker to fall back
    on).

    The listing excludes ``in_dev``-tier rows exactly as the UI's model-backend
    list does, so the backend count the operator sees is the count used here.
    """
    if preferred_model_backend_id is not None:
        preferred = await _validate_selected_model_backend(
            session,
            org_id=org_id,
            model_backend_id=preferred_model_backend_id,
            caller_team_id=caller_team_id,
            enforce_pipeline_team=enforce_pipeline_team,
            target_pipeline_owner_team_id=target_pipeline_owner_team_id,
        )
        return preferred.id
    if declared_model_backend_id is not None:
        declared_id = await _declared_template_agent_model_backend(
            session,
            org_id=org_id,
            declared_model_backend_id=declared_model_backend_id,
            caller_team_id=caller_team_id,
            enforce_pipeline_team=enforce_pipeline_team,
            target_pipeline_owner_team_id=target_pipeline_owner_team_id,
        )
        if declared_id is not None:
            return declared_id
    suitable, first_candidate = await _collect_suitable_template_agent_backends(
        session,
        org_id=org_id,
        caller_team_id=caller_team_id,
        enforce_pipeline_team=enforce_pipeline_team,
        target_pipeline_owner_team_id=target_pipeline_owner_team_id,
    )
    if not suitable:
        _raise_template_agent_backend_required(
            first_candidate,
            org_id=org_id,
            caller_team_id=caller_team_id,
            enforce_pipeline_team=enforce_pipeline_team,
            target_pipeline_owner_team_id=target_pipeline_owner_team_id,
        )
    if len(suitable) > 1:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={
                "error": _CODE_MODEL_BACKEND_CHOICE_REQUIRED,
                "detail": (
                    f"This organisation has {len(suitable)} model backends, so the new agent's backend cannot be chosen "
                    f"automatically. Choose the one the agent should use at {_TEMPLATE_MODEL_BACKENDS_PATH}, then either keep "
                    f"only that backend configured or create the '{primitive_name}' agent yourself with it and create the "
                    "pipeline again (an existing same-name agent is bound automatically)."
                ),
            },
        )
    return suitable[0].id


def _template_agent_schema_uuid(
    value: Any,
    *,
    slug: str,
    field: str,
) -> uuid.UUID | None:
    """Read an optional schema id from a shared agent-bundle entry.

    Only an explicit ``*_schema_id`` is copied. The entry is built by
    :func:`_agent_bundle_entry`, which resolves a sibling-slug schema reference
    only when the caller supplied a slug → id map. This create path installs no
    sibling schema primitives, so it passes an empty map and the entry carries
    no id for a slug-shaped ``input_schema`` / ``output_schema`` — the agent is
    created without that schema rather than inventing a binding. That is the
    one documented divergence from the install path (which installs the sibling
    schemas first); ``test_materialise_template_agent_pins_schema_slug_divergence``
    pins it. A malformed explicit id is logged and dropped; a well-formed id is
    left for the composite ``(id, version, organisation_id)`` foreign key to
    accept or reject, which is what keeps a cross-org schema from ever binding.
    """
    if value is None:
        return None
    if isinstance(value, uuid.UUID):
        return value
    if isinstance(value, str) and value:
        try:
            return uuid.UUID(value)
        except ValueError:
            _log.warning(
                "template agent %s declares %s=%s, which is not a schema id; the agent is created without that schema",
                _sanitise_log_value(slug),
                field,
                _sanitise_log_value(value),
            )
    return None


def _template_agent_connector_refs(value: Any) -> list[dict[str, Any]]:
    """Normalise a primitive's connector refs to the Agent column's shape.

    A bare-string ref (written by older library content) becomes a ref with no
    declared capabilities — the same normalisation ``AgentResponse`` applies on
    read, applied at write time so the stored row is already canonical.
    """
    if not isinstance(value, list):
        return []
    refs: list[dict[str, Any]] = []
    for item in value:
        if isinstance(item, dict):
            refs.append(item)
        elif isinstance(item, str):
            refs.append({"connector_type": item, "capabilities": []})
    return refs


def _template_agent_capabilities(value: Any) -> list[str]:
    """Keep only the string entries of a primitive's environment capabilities."""
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str)]


def _template_agent_token_budget(value: Any) -> int | None:
    """Read a token budget; the column's check constraint requires ``> 0``."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and value > 0:
        return value
    return None


def _template_agent_entry_or_422(primitive: Any) -> dict[str, Any]:
    try:
        return _agent_bundle_entry(primitive, {})
    except CollectionInstallError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"error": _CODE_TEMPLATE_AGENT_INVALID, "detail": str(exc)},
        ) from exc


def _template_agent_shape(entry: Mapping[str, Any], primitive_name: str) -> tuple[str, str | None]:
    kind = entry.get("kind") or "inline_llm"
    if kind not in AGENT_KINDS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"error": _CODE_TEMPLATE_AGENT_INVALID, "detail": f"The library agent '{primitive_name}' declares unsupported kind '{kind}'."},
        )
    schema_profile = entry.get("schema_profile")
    if schema_profile is not None and schema_profile not in _VALID_SCHEMA_PROFILES:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"error": _CODE_TEMPLATE_AGENT_INVALID, "detail": f"The library agent '{primitive_name}' declares invalid schema_profile '{schema_profile}'."},
        )
    return kind, schema_profile


def _require_template_agent_secret_use(entry: Mapping[str, Any], secret_use_allowed: bool) -> None:
    if entry.get("secret_refs") and not secret_use_allowed:
        raise PermissionDenied(
            permission=SECRET_USE_PERMISSION,
            required_role=resolve_required(SECRET_USE_PERMISSION),
            actual_role=None,
            reason="not_granted",
        )


def _template_agent_prompt(entry: Mapping[str, Any], primitive_name: str) -> str:
    prompt_template = entry.get("prompt_template")
    if not isinstance(prompt_template, str) or not prompt_template.strip():
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={
                "error": _CODE_TEMPLATE_AGENT_INVALID,
                "detail": (f"The library agent '{primitive_name}' has no prompt template, so it cannot be created as an agent. Install a usable agent from the Library, then create the pipeline again."),
            },
        )
    return prompt_template


def _template_agent_commands(entry: Mapping[str, Any]) -> list[str] | None:
    raw_commands = entry.get("agent_commands")
    if isinstance(raw_commands, list) and raw_commands and not any(not isinstance(command, str) or not command for command in raw_commands):
        return list(raw_commands)
    return None


def _validate_template_agent_content(prompt_template: str, agent_commands: list[str] | None, primitive_name: str) -> None:
    try:
        validate_agent_git_content_values(prompt_template=prompt_template, agent_commands=agent_commands)
    except GitContentRefError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"error": _CODE_TEMPLATE_AGENT_INVALID, "detail": f"The library agent '{primitive_name}' cannot be created: {exc}"},
        ) from exc


def _template_agent_schema_version(schema_id: uuid.UUID | None, raw_version: Any) -> str:
    if schema_id is not None and isinstance(raw_version, str) and raw_version:
        return raw_version
    return "latest"


@dataclass(frozen=True)
class _TemplateAgentVersionContext:
    org_id: uuid.UUID
    account_id: uuid.UUID
    slug: str
    agent: Agent
    entry: dict[str, Any]
    primitive_name: str
    kind: str
    schema_profile: str | None
    prompt_template: str
    agent_commands: list[str] | None
    content: Mapping[str, Any]
    model_backend_id: uuid.UUID | None
    secret_use_allowed: bool
    secret_use_actor: SecretUseActor | None


async def _materialize_template_agent_version(
    session: AsyncSession,
    context: _TemplateAgentVersionContext,
) -> Any:
    entry = context.entry
    if not is_versioned_agent_entry(entry):
        return None
    agent = context.agent
    entry["slug"] = await ensure_imported_agent_slug(session, context.org_id, agent, entry.get("slug") or context.slug)
    try:
        return await materialize_agent_version(
            session,
            org_id=context.org_id,
            created_by=context.account_id,
            agent=agent,
            ad=entry,
            resolved_agent_fields={
                "kind": context.kind,
                "harness": entry.get("harness"),
                "model_class": entry.get("model_class"),
                "prompt_template": context.prompt_template,
                "agent_commands": context.agent_commands,
                "token_budget": entry.get("token_budget"),
                "parameter_schema_id": getattr(agent, "parameter_schema_id", None),
                "input_schema_id": getattr(agent, "input_schema_id", None),
                "input_schema_version": getattr(agent, "input_schema_version", None),
                "output_schema_id": getattr(agent, "output_schema_id", None),
                "output_schema_version": getattr(agent, "output_schema_version", None),
                "schema_profile": context.schema_profile,
                "required_environment_capabilities": _template_agent_capabilities(context.content.get("required_environment_capabilities")),
                "model_backend_id": context.model_backend_id,
            },
            secret_use_allowed=context.secret_use_allowed,
            secret_use_actor=context.secret_use_actor,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"error": _CODE_TEMPLATE_AGENT_INVALID, "detail": f"The library agent '{context.primitive_name}' cannot be created: {exc}"},
        ) from exc


async def _materialise_template_agent(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    account_id: uuid.UUID,
    slug: str,
    secret_use_allowed: bool = False,
    secret_use_actor: SecretUseActor | None = None,
    model_backend_id: uuid.UUID | None = None,
    caller_team_id: uuid.UUID | None = None,
) -> uuid.UUID | None:
    """Create the org's companion agent for a workflow's sibling-agent slug.

    FAR-2891: the day-1 starter must run in a FRESH self-hosted org, where the
    agent the workflow names has never been installed. The workflow's node
    carries only the sibling primitive's slug, so the agent is created from
    that primitive's content: name, prompt, schema ids, connector refs,
    environment capabilities, retry policy and token budget. It reuses the
    shared :func:`farna.db.crud.agent.create_agent` write and the shared
    git-content save gate rather than duplicating either.

    Returns ``None`` (leaving the node unbound for the editor's picker) when
    the slug names no agent primitive, or when more than one same-name agent
    already exists — an ambiguous name is never resolved by creating a
    duplicate. A primitive that names an agent with no usable prompt template
    (or whose prompt carries an unpinned ``git+`` ref) is not silently dropped:
    it raises a structured ``422 template_agent_invalid`` so the operator learns
    why the workflow cannot be made runnable.
    """
    primitive = await get_primitive_by_slug(session, org_id, "agent", slug, explicit_org_filter=org_id)
    if primitive is None:
        return None
    primitive_name = getattr(primitive, "name", None)
    if not isinstance(primitive_name, str) or not primitive_name:
        return None
    # Re-check the name here, not only in the resolver: this function runs only
    # after the resolver failed to find a UNIQUE match, which includes the
    # ambiguous case. Creating a second same-name agent there would be wrong.
    #
    # Known, accepted race: this is check-then-create and the agent name has no
    # DB uniqueness constraint, so two concurrent create-pipeline requests in a
    # fresh org can both observe no agent and each create one. The duplicate is
    # benign — both carry the same primitive content and a later resolve treats
    # the name as ambiguous rather than silently picking one — so this is
    # documented acceptance, not a correctness guarantee of exactly-one.
    if await list_agents_by_name(session, org_id=org_id, name=primitive_name):
        return None

    content = getattr(primitive, "content_json", None)
    if not isinstance(content, dict):
        content = {}
    # Map the primitive to Agent fields through the SAME shared mapper the
    # collection install / upgrade path uses (``_agent_bundle_entry``) instead
    # of re-implementing it, so the fields it covers — name, prompt,
    # description, checks, connector refs, retry policy, token budget and any
    # explicit ``*_schema_id`` — materialise identically whichever entry point
    # created the agent. The entry is built with an empty slug → id map: this
    # create path installs no sibling schema primitives, so a slug-shaped
    # ``input_schema`` / ``output_schema`` stays unresolved (the agent is
    # created without it) rather than binding an invented id. That one
    # divergence from install is documented on ``_agent_bundle_entry`` and
    # pinned by a test.
    entry = _template_agent_entry_or_422(primitive)
    kind, schema_profile = _template_agent_shape(entry, primitive_name)
    _require_template_agent_secret_use(entry, secret_use_allowed)
    prompt_template = _template_agent_prompt(entry, primitive_name)
    agent_commands = _template_agent_commands(entry)
    _validate_template_agent_content(prompt_template, agent_commands, primitive_name)

    selected_model_backend_id = await _select_template_agent_model_backend(
        session,
        org_id=org_id,
        primitive_name=primitive_name,
        declared_model_backend_id=_template_agent_declared_backend(content.get("model_backend_id")),
        preferred_model_backend_id=model_backend_id,
        caller_team_id=caller_team_id,
        enforce_pipeline_team=True,
        target_pipeline_owner_team_id=None,
    )
    description = entry.get("description")
    if not isinstance(description, str) or not description:
        description = f"Created from the '{primitive_name}' library agent while installing a workflow."

    # ``required_environment_capabilities`` is not part of the shared bundle
    # entry (the install materialiser does not carry it either), so it is read
    # straight from the primitive to preserve this path's existing behaviour.
    # ``library_id`` points at the primitive's DB row when it has one; a
    # built-in primitive lives in the in-code registry with no
    # ``library_primitives`` row, so the FK is left NULL for it.
    persisted_primitive = await get_library_primitive(session, primitive.id)
    input_schema_id = _template_agent_schema_uuid(entry.get("input_schema_id"), slug=slug, field="input_schema_id")
    output_schema_id = _template_agent_schema_uuid(entry.get("output_schema_id"), slug=slug, field="output_schema_id")
    input_schema_version = _template_agent_schema_version(input_schema_id, entry.get("input_schema_version"))
    output_schema_version = _template_agent_schema_version(output_schema_id, entry.get("output_schema_version"))
    workspace = await ensure_default_workspace(
        session,
        org_id=org_id,
        created_by=account_id,
    )
    agent = await create_agent(
        session,
        org_id=org_id,
        workspace_id=workspace.id,
        account_id=account_id,
        name=primitive_name,
        prompt_template=prompt_template,
        description=description,
        model_backend_id=selected_model_backend_id,
        input_schema_id=input_schema_id,
        input_schema_version=input_schema_version,
        output_schema_id=output_schema_id,
        output_schema_version=output_schema_version,
        connector_type_refs=_template_agent_connector_refs(entry.get("connector_type_refs")),
        required_environment_capabilities=_template_agent_capabilities(content.get("required_environment_capabilities")),
        retry_policy=entry["retry_policy"] if isinstance(entry.get("retry_policy"), dict) else {},
        token_budget=_template_agent_token_budget(entry.get("token_budget")),
        checks=entry.get("checks"),
        library_id=primitive.id if persisted_primitive is not None else None,
        agent_commands=agent_commands,
        schema_profile=schema_profile,
        kind=kind,
        is_executable=entry["is_executable"],
    )
    materialized_version = await _materialize_template_agent_version(
        session,
        _TemplateAgentVersionContext(
            org_id=org_id,
            account_id=account_id,
            slug=slug,
            agent=agent,
            entry=entry,
            primitive_name=primitive_name,
            kind=kind,
            schema_profile=schema_profile,
            prompt_template=prompt_template,
            agent_commands=agent_commands,
            content=content,
            model_backend_id=selected_model_backend_id,
            secret_use_allowed=secret_use_allowed,
            secret_use_actor=secret_use_actor,
        ),
    )
    # Provenance: the agent was created as a side effect of installing a
    # workflow, so the audit trail must name the library slug, not only the
    # pipeline request that triggered it.
    audit_payload: dict[str, Any] = {"source": "library_workflow", "library_slug": slug}
    if materialized_version is not None:
        audit_payload["agent_version_id"] = str(materialized_version.id)
        audit_payload["agent_version"] = materialized_version.version_no
        audit_payload["agent_version_source"] = materialized_version.source
        audit_payload["agent_version_status"] = materialized_version.status
    await append_audit_event(
        session,
        org_id=org_id,
        event_type="agent_created",
        actor_user_id=account_id,
        resource_type="agent",
        resource_id=agent.id,
        payload_json=audit_payload,
    )
    return agent.id


def _build_template_node_id_map(graph_nodes: list[dict[str, Any]]) -> dict[str, str]:
    """Map each template node's human-readable id to a stable UUID string."""
    node_id_map: dict[str, str] = {}
    for node in graph_nodes:
        tid = node.get("id", "")
        if tid:
            node_id_map[tid] = str(uuid.uuid4())
    return node_id_map


def _node_label(
    node: dict[str, Any],
    agents: list[dict[str, Any]],
    agent_index: int | None,
) -> str:
    """Compute the display label for a template node.

    Manual-gate nodes always prefer their own label; otherwise an in-range
    ``agent_index`` falls back to the referenced agent's name, and a workflow
    node falls back to its ``agent`` slug so the installed node is identifiable
    in the editor.
    """
    if node.get("node_type") == "manual":
        return cast(str, node.get("label", "Manual Gate"))
    if agent_index is not None and agent_index < len(agents):
        return cast(str, node.get("label") or agents[agent_index].get("name", "Agent"))
    return cast(str, node.get("label") or node.get("agent") or "Node")


def _convert_template_nodes(
    graph_nodes: list[dict[str, Any]],
    agents: list[dict[str, Any]],
    node_id_map: dict[str, str],
) -> list[dict[str, Any]]:
    """Convert template graph nodes to pipeline graph nodes.

    Template nodes use ``agent_index`` to reference template agents. The
    agent definition is embedded in the node metadata so the frontend can
    resolve it later when the user configures real agents.

    Every live graph-node field the template declares is carried verbatim
    (connector bindings, router/HITL config, sandbox fields, ...) through the
    shared ``copy_template_node_fields`` helper, so this path cannot silently
    drop a field the live graph model supports.
    """
    pipeline_nodes: list[dict[str, Any]] = []
    for node in graph_nodes:
        tid = node.get("id", "")
        agent_index = node.get("agent_index")
        pipeline_node = copy_template_node_fields(node)
        pipeline_node["id"] = node_id_map.get(tid, tid or str(uuid.uuid4()))
        # Router/HITL configs point at other nodes by id; those ids are
        # regenerated above, so remap the references onto the new node ids.
        remap_template_node_references(pipeline_node, node_id_map)
        pipeline_node.setdefault("node_type", "agent")
        pipeline_node.setdefault("position", {"x": 0, "y": 0})
        pipeline_node.setdefault("label", _node_label(node, agents, agent_index))
        if isinstance(agent_index, int) and not isinstance(agent_index, bool) and 0 <= agent_index < len(agents):
            pipeline_node["template_agent"] = agents[agent_index]
        elif node.get("agent"):
            # A workflow node names its sibling agent primitive by slug instead
            # of an ``agent_index``. Preserve the reference so a later agent
            # configuration step can resolve it — dropping it left only the
            # display label and lost the identity of the agent slot.
            pipeline_node["template_agent"] = {"slug": node["agent"]}
        if node.get("node_type") == "manual":
            # FAR-889: carry the output-schema id through to the pipeline node
            # so the write-path guard accepts template manual gates.
            # ``output_schema_pin`` / ``output_schema_json`` are carried by
            # ``copy_template_node_fields`` above.
            pipeline_node["output_schema_id"] = node.get("output_schema_id")

        pipeline_nodes.append(pipeline_node)
    return pipeline_nodes


def _convert_template_edges(
    edges: list[dict[str, Any]],
    node_id_map: dict[str, str],
) -> list[dict[str, Any]]:
    """Convert template edges to pipeline edge format.

    Source/target are mapped through ``node_id_map`` so human-readable
    template IDs become UUIDs. Every live graph-edge field the template
    declares (conditional expression, HITL gate config, retry block, ports,
    compensation target) is preserved.
    """
    pipeline_edges: list[dict[str, Any]] = []
    for edge in edges:
        old_source = edge.get("source", edge.get("source_node_id", ""))
        old_target = edge.get("target", edge.get("target_node_id", ""))
        pipeline_edge = copy_template_edge_fields(edge)
        pipeline_edge["id"] = str(uuid.uuid4())
        pipeline_edge["source_node_id"] = node_id_map.get(old_source, old_source)
        pipeline_edge["target_node_id"] = node_id_map.get(old_target, old_target)
        pipeline_edge.setdefault("edge_type", "normal")
        # FAR-2927: ``on_failure_target`` is a node reference too, so remap it
        # onto the materialised ids like the endpoints. An unmapped value
        # references a node outside the template and is left as-is.
        failure_target = pipeline_edge.get("on_failure_target")
        if isinstance(failure_target, str) and failure_target in node_id_map:
            pipeline_edge["on_failure_target"] = node_id_map[failure_target]
        default_target = pipeline_edge.get("default_target")
        if isinstance(default_target, str) and default_target in node_id_map:
            pipeline_edge["default_target"] = node_id_map[default_target]
        pipeline_edges.append(pipeline_edge)
    return pipeline_edges


def _add_pipeline_edges(
    session: AsyncSession,
    org_id: uuid.UUID,
    pipeline: Any,
    edges: list[dict[str, Any]],
) -> None:
    """Persist converted template edges as PipelineEdge rows for a new pipeline."""
    for edge_data in edges:
        session.add(
            PipelineEdge(
                id=uuid.uuid4(),
                organisation_id=org_id,
                pipeline_id=pipeline.id,
                # ADR 070 Phase 1A: the installed edges become the new pipeline's
                # live graph, so they take its owner (migration 0369).
                owner_team_id=pipeline.owner_team_id,
                source_node_id=uuid.UUID(edge_data["source_node_id"]),
                target_node_id=uuid.UUID(edge_data["target_node_id"]),
                edge_type=edge_data["edge_type"],
                condition_expression=edge_data.get("condition_expression"),
                hitl_review_config=edge_data.get("hitl_review_config"),
                retry=copy.deepcopy(edge_data.get("retry")),
                on_failure_target=edge_data.get("on_failure_target"),
                max_iterations=edge_data.get("max_iterations"),
                default_target=edge_data.get("default_target"),
                source_port=edge_data.get("source_port", "out"),
                target_port=edge_data.get("target_port", "in"),
            )
        )


def _pipeline_from_template_response(
    pipeline: Any,
    primitive_id: uuid.UUID,
    agent_count: int,
    edge_count: int,
    ready_to_run: bool,
) -> PipelineFromTemplateResponse:
    """Build the pipeline-from-template response from a freshly created pipeline."""
    return PipelineFromTemplateResponse(
        id=pipeline.id,
        organisation_id=pipeline.organisation_id,
        name=pipeline.name,
        description=pipeline.description,
        visibility=pipeline.visibility,
        template_source_id=primitive_id,
        agent_count=agent_count,
        edge_count=edge_count,
        ready_to_run=ready_to_run,
        created_at=pipeline.created_at,
        updated_at=pipeline.updated_at,
    )


def _template_graph_node_ids(graph_nodes: list[dict[str, Any]]) -> set[str]:
    """Return the node ids a graph declares, empty when any node is unusable."""
    node_ids: set[str] = set()
    for node in graph_nodes:
        node_id = node.get("id") if isinstance(node, dict) else None
        if not isinstance(node_id, str) or not node_id:
            return set()
        node_ids.add(node_id)
    return node_ids


def _assert_instantiable_pipeline_source(primitive: Any) -> None:
    """Reject a primitive that cannot be installed as a pipeline.

    A ``pipeline_template`` always installs. A ``workflow`` installs only when
    it carries the graph the shared builder consumes — a non-empty node list
    with a unique id per node, and edges (when present) that connect declared
    nodes. A malformed workflow graph is a client error: without this check the
    edge writer would raise ``ValueError`` on a non-UUID node reference and
    surface a 500. Any other primitive type keeps its original rejection.
    """
    if primitive.primitive_type == "pipeline_template":
        return
    if primitive.primitive_type != "workflow":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Primitive type '{primitive.primitive_type}' is not a pipeline_template",
        )
    graph_nodes, _agents, edges = _template_graph_parts(primitive.content_json or {})
    node_ids = _template_graph_node_ids(graph_nodes)
    if not graph_nodes or len(node_ids) != len(graph_nodes):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Primitive type 'workflow' does not carry a usable graph (a non-empty graph_nodes/nodes list with one id per node)",
        )
    for edge in edges:
        source = edge.get("source", edge.get("source_node_id")) if isinstance(edge, dict) else None
        target = edge.get("target", edge.get("target_node_id")) if isinstance(edge, dict) else None
        if source not in node_ids or target not in node_ids:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Primitive type 'workflow' has an edge that does not connect two declared nodes",
            )


@router.post(
    "/{primitive_id}/create-pipeline",
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(audited("pipeline_created_from_template", "pipeline", principal_dep=get_current_tenant_user))],
)
@handle_db_errors(_CODE_LIBRARY_CREATE_PIPELINE_TEMPLATE)
async def create_pipeline_from_template_endpoint(
    primitive_id: uuid.UUID,
    req: CreatePipelineFromTemplateRequest,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_PERMISSION_PIPELINE_CREATE),
    # FAR-2891: this path can materialise the workflow's companion Agent from a
    # library primitive, so it must enforce the agent authorization boundary
    # too. Without this a scoped key holding ``pipeline.create`` but not
    # ``agent.create`` could create an agent here, bypassing the boundary
    # ``POST /api/v1/agents`` and ``onboarding.seed_examples`` enforce. The
    # dependency is unconditional (matching seed_examples): the permission is
    # part of what this route can do, whether or not a given request happens to
    # create an agent.
    _agent_perm: TenantPrincipal = require_permission("agent.create"),
) -> PipelineFromTemplateResponse:
    try:
        # TOCTOU fix (#328): the primitive read MUST happen inside the same
        # transaction as the pipeline create.  Previously the read was outside
        # the transaction, so a concurrent delete/modify could create a pipeline
        # from a stale or deleted source.
        async with session.begin():
            await _set_rls_context(session, principal)
            if req.model_backend_id is not None:
                await _validate_selected_model_backend(
                    session,
                    org_id=principal.organisation_id,
                    model_backend_id=req.model_backend_id,
                    caller_team_id=getattr(principal, "team_id", None),
                    enforce_pipeline_team=True,
                    target_pipeline_owner_team_id=None,
                )

            primitive = await get_primitive(session, principal.organisation_id, primitive_id)
            if primitive is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Primitive {primitive_id} not found",
                )

            _assert_instantiable_pipeline_source(primitive)
            # A template cannot materialise triggers (this route creates no
            # Trigger rows), so a template that declares one is refused loudly
            # rather than installed with a trigger that would never fire.
            if template_declares_triggers(primitive.content_json or {}):
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=f"Pipeline template '{primitive.name}' declares triggers; {TRIGGERS_UNSUPPORTED_MESSAGE}.",
                )

            name, description, graph_nodes, edges, agent_count, edge_count = _build_pipeline_from_template(
                primitive,
                req.name,
                req.description,
            )

            # FAR-2872: a workflow node names its agent by the sibling
            # primitive's slug; resolve that to a real agent in this org when
            # the match is unambiguous so the new pipeline is saveable and
            # runnable without a manual binding step. FAR-2891: a fresh org has
            # no such agent yet, so the companion agent is materialised from
            # the library primitive instead (requires a model backend).
            await _bind_template_agent_slugs(
                session,
                principal.organisation_id,
                graph_nodes,
                account_id=principal.account_id,
                secret_use_allowed=_secret_use_allowed(principal),
                secret_use_actor=actor_from_principal(principal),
                model_backend_id=req.model_backend_id,
                caller_team_id=getattr(principal, "team_id", None),
            )

            # FAR-2887: a template's connector binding names a TYPE, never a
            # live instance in this org. Resolve it to an ACTIVE instance here
            # and rewrite the persisted binding to the live ``ConnectorBinding``
            # shape; an unresolvable type is a loud 422 (see the arm below), so
            # a foreign/unresolvable binding is never persisted.
            await materialise_connector_bindings(session, principal.organisation_id, graph_nodes, item_name=primitive.name)

            # FAR-3512: the template materialiser persists graph_nodes_json
            # directly, so it runs the same node environment-profile validation
            # (flag, type, same-org existence, team visibility) BEFORE creating
            # the pipeline row.
            from farna.api.routes.pipelines import _validate_node_agent_version_bindings, _validate_node_environment_profile_bindings

            await _validate_node_environment_profile_bindings(
                session,
                graph_nodes,
                principal.organisation_id,
                None,
            )
            await enforce_graph_secret_use(
                session,
                actor=actor_from_principal(principal),
                org_id=principal.organisation_id,
                surface=SURFACE_PIPELINE_NODE_ENV_VAR,
                resource_id=None,
                incoming_nodes=graph_nodes,
                stored_nodes=None,
                operation="library.create_pipeline_from_template",
                resource_type="pipeline",
                policy=SecretUsePolicy(is_new_resource=True, copy_or_import=True),
                audit_context={"primitive_id": str(primitive_id)},
            )
            await _validate_node_agent_version_bindings(
                session,
                graph_nodes,
                principal.organisation_id,
            )
            workspace = await ensure_default_workspace(
                session,
                org_id=principal.organisation_id,
                created_by=principal.account_id,
            )
            pipeline = await create_pipeline(
                session,
                org_id=principal.organisation_id,
                name=name,
                account_id=principal.account_id,
                description=description,
                workspace_id=workspace.id,
                org_role=principal.org_role,
                run_context_defaults={"library_source_id": str(primitive_id), "library_template_name": primitive.name},
            )
            # FAR-889: reject manual nodes without output schemas at write time.
            enforce_manual_node_output_schemas(graph_nodes)
            # FAR-3193: refuse a sandbox node whose command configuration the
            # run snapshot would reject. Runs AFTER ``_bind_template_agent_slugs``
            # (above) so a node bound to an existing Agent is evaluated with
            # that Agent's ``agent_commands`` overlaid — the SAME Agent state the
            # run snapshot materialises. Routes through the SHARED
            # ``validate_sandbox_command_overlay`` helper (never a copy of the
            # rule) and is deliberately not the full ``validate_definition``.
            # A conflict is REFUSED rather than reconciled: the
            # bound Agent may be shared by other pipelines, so overwriting its
            # commands here would silently change them (the FAR-2008
            # trust-boundary lesson).
            from farna.core.graph_validator import validate_sandbox_command_overlay

            sandbox_overlay = await validate_sandbox_command_overlay({"nodes": graph_nodes}, session, name_bound_agent=True)
            if not sandbox_overlay.is_valid:
                first_error = next(issue for issue in sandbox_overlay.issues if issue.severity == "error")
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail=first_error.message,
                )
            pipeline.graph_nodes_json = graph_nodes
            _add_pipeline_edges(session, principal.organisation_id, pipeline, edges)
            # FAR-1515 MAJOR 4 parity: the materialised graph must not pin a
            # connector that is team-private to another team. Same named 409 as
            # every other graph-save path, raised inside the mutation
            # transaction so the whole create rolls back.
            await _enforce_imported_connector_team_gate(
                session,
                org_id=principal.organisation_id,
                owner_team_id=pipeline.owner_team_id,
                bindings=extract_connector_bindings(graph_nodes),
            )
            await record_graph_secret_ref_stamps(
                session,
                org_id=principal.organisation_id,
                surface=SURFACE_PIPELINE_NODE_ENV_VAR,
                resource_id=pipeline.id,
                nodes=graph_nodes,
                pipeline_default_profile_id=getattr(pipeline, "environment_profile_id", None),
            )
            await session.flush()
            # FAR-2819: assigning ``graph_nodes_json`` above dirties the row, so
            # the flush issues an UPDATE whose server-side ``onupdate`` expires
            # ``updated_at``. Reading it after this ``session.begin()`` block
            # closes would lazy-load outside a transaction on an
            # ``autobegin=False`` session (the DI default) and raise
            # ``InvalidRequestError`` — surfaced as the session-contract 500.
            # Reload the row inside the transaction (the same pattern the
            # lifecycle-map create endpoint uses) so the response builder reads
            # fully-loaded timestamps after commit.
            await session.refresh(pipeline)
    except HTTPException:
        raise
    except PermissionDenied as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=str(exc),
        ) from None
    except ConnectorBindingUnresolvedError as exc:
        # FAR-2887: a template bound a connector type this organisation has no
        # active instance for. Refuse clearly (422) instead of persisting a
        # binding the live write model rejects and the node could never resolve.
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from None
    except IntegrityError:
        _log.exception(_CODE_LIBRARY_CREATE_PIPELINE_TEMPLATE)
        raise _conflict_error() from None
    except ProgrammingError:
        _log.exception(_CODE_LIBRARY_CREATE_PIPELINE_TEMPLATE)
        raise _not_implemented_error() from None

    return _pipeline_from_template_response(
        pipeline,
        primitive_id,
        agent_count,
        edge_count,
        ready_to_run=bool(graph_nodes),
    )


@router.post(
    "/{primitive_id}/create-lifecycle-map",
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(audited("lifecycle_map_created", "lifecycle_map", principal_dep=get_current_tenant_user))],
)
@handle_db_errors("library.create_lifecycle_map_from_primitive_endpoint")
async def create_lifecycle_map_from_primitive_endpoint(
    primitive_id: uuid.UUID,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission("library.copy"),
    settings: Settings = Depends(get_settings),
) -> LifecycleMapResponse:
    """Copy-to-adapt a ``lifecycle_map`` library primitive into a real map.

    Creates a NEW lifecycle map in the org from the primitive's exported
    content (name collisions are suffixed with "(imported)"), so a shared map
    can be copied and adapted without touching the source.
    """
    require_in_dev_operator(
        principal,
        _GRANT_LIBRARY_SEARCH_IN_DEV,
        require_dev_mode=True,
        settings=settings,
    )
    try:
        async with session.begin():
            await _set_rls_context(session, principal)
            primitive = await get_primitive(session, principal.organisation_id, primitive_id)
            if primitive is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Primitive {primitive_id} not found",
                )
            if primitive.primitive_type != LIFECYCLE_MAP_PRIMITIVE_TYPE:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=(f"Primitive type '{primitive.primitive_type}' is not '{LIFECYCLE_MAP_PRIMITIVE_TYPE}'"),
                )
            workspace = await ensure_default_workspace(
                session,
                org_id=principal.organisation_id,
                created_by=principal.account_id,
            )
            lifecycle_map = await materialize_map_from_primitive(
                session,
                org_id=principal.organisation_id,
                workspace_id=workspace.id,
                account_id=principal.account_id,
                primitive=primitive,
            )
            await session.refresh(lifecycle_map)
    except LifecycleMapPipelineConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from None
    except (LifecycleMapBundleError, LifecycleMapContentError) as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from None
    except IntegrityError:
        _log.exception("library.create_lifecycle_map_from_primitive_endpoint")
        raise _conflict_error() from None
    except ProgrammingError:
        _log.exception("library.create_lifecycle_map_from_primitive_endpoint")
        raise _not_implemented_error() from None
    except SQLAlchemyError:
        _log.exception("create_lifecycle_map_from_primitive_endpoint: SQLAlchemyError")
        raise _unavailable_error() from None
    return LifecycleMapResponse.model_validate(lifecycle_map)


# ---------------------------------------------------------------------------
# Collection authoring lifecycle (FAR-760)
# ---------------------------------------------------------------------------


@router.post(
    "/collections",
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(audited("library_collection_created", "library_collection", principal_dep=get_current_tenant_user))],
)
@handle_db_errors("library.create_collection_endpoint")
async def create_collection_endpoint(
    req: CollectionCreateRequest,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_LIBRARY_WRITE),
) -> CollectionResponse:
    """Create a new library collection (status=draft)."""
    org_id = _require_organisation_id(principal)
    await _require_library_collection_flag(org_id)
    try:
        async with session.begin():
            await _set_rls_context(session, principal)
            await validate_owner_team_for_create(session, principal, req.owner_team_id)
            existing = await get_primitive_by_slug(session, org_id, "library_collection", req.slug)
            if existing is not None:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Collection with slug '{req.slug}' already exists",
                )
            prim = await create_library_primitive(
                session,
                org_id=org_id,
                source="local",
                primitive_type="library_collection",
                name=req.name,
                slug=req.slug,
                description=req.description,
                author=principal.account_id.hex,
                version="1.0",
                tags=[],
                # ``manifest_pins`` is the CANONICAL key the install/upgrade
                # readers look for (and what the in-code registry seed data
                # writes). The previous ``"pins"`` key was never read back, so
                # API-authored collections resolved no pins on install.
                content_json={"manifest_pins": [p.model_dump() for p in req.manifest_pins]},
                source_url=None,
                forked_from=None,
                checksum=None,
                ed25519_signature=None,
                verified=None,
                download_count=None,
                average_rating=None,
                review_count=None,
                owner_team_id=req.owner_team_id,
                visibility=req.visibility,
                account_id=principal.account_id,
                tier="native",
            )
            prim.status = "draft"
            prim.manifest_pins = [p.model_dump() for p in req.manifest_pins]
            await session.flush()
    except IntegrityError:
        _log.exception("library.create_collection_endpoint")
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Collection with slug '{req.slug}' already exists",
        ) from None
    except ProgrammingError:
        _log.exception("library.create_collection_endpoint")
        raise _not_implemented_error() from None
    except SQLAlchemyError:
        _log.exception("create_collection_endpoint: SQLAlchemyError")
        raise _unavailable_error() from None
    return _collection_response(prim)


@router.patch(
    "/collections/{primitive_id}",
    dependencies=[Depends(audited("library_collection_updated", "library_collection", principal_dep=get_current_tenant_user))],
)
@handle_db_errors("library.update_collection_endpoint")
async def update_collection_endpoint(
    primitive_id: uuid.UUID,
    req: CollectionUpdateRequest,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_LIBRARY_WRITE),
) -> CollectionResponse:
    """Update a draft collection's manifest pins."""
    org_id = _require_organisation_id(principal)
    await _require_library_collection_flag(org_id)
    try:
        async with session.begin():
            await _set_rls_context(session, principal)
            prim = await _load_draft_collection(session, org_id, primitive_id)
            prim.manifest_pins = [p.model_dump() for p in req.manifest_pins]
            prim.content_json = {"manifest_pins": prim.manifest_pins}
            await session.flush()
    except HTTPException:
        raise
    except ProgrammingError:
        _log.exception("library.update_collection_endpoint")
        raise _not_implemented_error() from None
    except SQLAlchemyError:
        _log.exception("update_collection_endpoint: SQLAlchemyError")
        raise _unavailable_error() from None
    return _collection_response(prim)


@router.post(
    "/collections/{primitive_id}/publish",
    status_code=status.HTTP_200_OK,
    dependencies=[Depends(audited("library_collection_published", "library_collection", principal_dep=get_current_tenant_user))],
)
@handle_db_errors("library.publish_collection_endpoint")
async def publish_collection_endpoint(
    primitive_id: uuid.UUID,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_LIBRARY_WRITE),
) -> CollectionResponse:
    """Publish a draft collection — validates pins and sets status=published."""
    org_id = _require_organisation_id(principal)
    await _require_library_collection_flag(org_id)
    try:
        async with session.begin():
            await _set_rls_context(session, principal)
            prim = await _load_draft_collection(session, org_id, primitive_id)

            pins = prim.manifest_pins or []
            errors = await _validate_manifest_pins(pins, session, org_id)
            if errors:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=f"Validation failed: {'; '.join(errors)}",
                )

            prim.status = "published"
            await session.flush()
    except HTTPException:
        raise
    except ProgrammingError:
        _log.exception("library.publish_collection_endpoint")
        raise _not_implemented_error() from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, "library.publish_collection_endpoint")
        _log.exception("publish_collection_endpoint: SQLAlchemyError")
        raise _unavailable_error() from None

    # FAR-759: back-propagate the published version to installed orgs and fork
    # copies via the existing update machinery (no-op when the collection has
    # no version group). Runs OUTSIDE the route transaction — the notifier
    # opens its own, and fails open with a log.
    await notify_importers_of_update(session, org_id, prim.id)
    return _collection_response(prim)


# ---------------------------------------------------------------------------
# Collection install / uninstall (FAR-762)
# ---------------------------------------------------------------------------


class CollectionUninstallRequest(BaseModel):
    install_id: uuid.UUID


class CollectionInstallBatchRequest(BaseModel):
    """Independent collection installs in one call (FAR-2883).

    ``collection_ids`` are library primitive ids (collections, templates or
    legacy workflows); each is installed independently and reports its own
    outcome. ``owner_team_id``, when supplied, assigns the whole batch to that
    team through the same create-path team gate every team-owned resource uses.
    """

    collection_ids: list[uuid.UUID] = Field(..., min_length=1, max_length=50)
    owner_team_id: uuid.UUID | None = None


class CollectionInstallBatchItemResponse(BaseModel):
    """One bundle's independent outcome from a batch install (FAR-2883)."""

    collection_id: uuid.UUID
    outcome: Literal["installed", "already_installed", "failed"]
    install_id: uuid.UUID | None = None
    owner_team_id: uuid.UUID | None = None
    reason: str | None = None
    pending_prerequisites: list[dict[str, Any]] = Field(default_factory=list)


class CollectionInstallBatchResponse(BaseModel):
    items: list[CollectionInstallBatchItemResponse]


class CollectionInstallRequest(BaseModel):
    """Optional install-time configuration for a collection install (FAR-2958).

    ``tier_backend_mapping`` binds one of the organisation's model backends to
    each review tier of an entry that ships the risk-tiered review content
    (entry 2), e.g. ``{"light": "<backend-id>", "standard": "...", "deep": "..."}``.
    The mapping is stored on the install record, so editing the entry later
    never rewrites it. A PARTIAL mapping is accepted on purpose — the install is
    then reported NOT READY naming each unbound tier rather than a tier
    silently falling back to whatever backend its node carries. An unknown tier
    or a blank backend id is refused with 422.

    ``accept_licence_gate_baseline`` is the licence gate entry's EXPLICIT
    install-time acceptance (FAR-2935). It defaults to false, and the baseline is
    only captured when the authenticated operator sets it true. When true,
    ``licence_gate_manifests`` must carry the manifest snapshot being accepted;
    the installing operator's own account is the baseline owner (identity and
    timestamp are captured server-side — the body cannot supply an owner). When
    false or omitted, no baseline is written and the gate fails closed on the
    existing violations.
    """

    tier_backend_mapping: dict[str, str] | None = Field(
        default=None,
        description=_TIER_BACKEND_MAPPING_DESCRIPTION,
    )
    accept_licence_gate_baseline: bool = Field(
        default=False,
        description=("Explicitly accept the licence gate's current violations as the install baseline. The baseline owner is the authenticated operator; false/omitted writes no baseline and the gate fails closed on existing violations."),
    )
    licence_gate_manifests: dict[str, str] | None = Field(
        default=None,
        description=("The manifest snapshot the baseline accepts: repo-relative manifest path -> file text. Required when accept_licence_gate_baseline is true; the deterministic scanner reads this, never the model."),
    )
    licence_gate_licence_inventory: dict[str, str] | None = Field(
        default=None,
        description="Optional explicit package -> licence metadata used to resolve the accepted baseline scan.",
    )
    licence_gate_baseline_reason: str | None = Field(
        default=None,
        description="Why the operator accepts the baseline. Defaults to a standardised acceptance reason.",
    )
    licence_gate_baseline_expires_at: datetime | None = Field(
        default=None,
        description="When the accepted baseline stops suppressing. Defaults to the policy's baseline window.",
    )

    @model_validator(mode="after")
    def _acceptance_requires_manifests(self) -> Self:
        """Refuse an acceptance with nothing to accept, before any write."""
        if self.accept_licence_gate_baseline and not self.licence_gate_manifests:
            raise ValueError("accept_licence_gate_baseline requires a non-empty licence_gate_manifests snapshot")
        return self


class CollectionTierBackendMappingRequest(BaseModel):
    """Replace an existing install's tier → backend mapping (FAR-2973).

    The body is the operator's COMPLETE desired binding, so a tier omitted here
    becomes unbound and the readiness report names it. An unknown tier or a blank
    backend id is refused with 422 naming the fault.
    """

    tier_backend_mapping: dict[str, str] = Field(
        ...,
        description=_TIER_BACKEND_MAPPING_DESCRIPTION,
    )


class ReadinessRequirementResponse(BaseModel):
    """One unmet runnability requirement (FAR-2838)."""

    code: str
    detail: str


class LibraryReadinessResponse(BaseModel):
    """Structured runnability verdict for an install (FAR-2838).

    ``runnable`` mirrors the flat ``CollectionInstallResponse.runnable`` field;
    ``unmet`` names every requirement still missing, so a caller can show the
    operator what to do next instead of only that the pipeline cannot run.
    """

    runnable: bool
    unmet: list[ReadinessRequirementResponse] = Field(default_factory=list)


# Public route-module name requested by the library contract. The distinct
# class name keeps the generated OpenAPI component namespace stable: the health
# routes already publish a component named ``ReadinessResponse``.
ReadinessResponse = LibraryReadinessResponse


class CollectionInstallResponse(BaseModel):
    install_id: uuid.UUID
    collection_id: uuid.UUID
    collection_version: str | None
    organisation_id: uuid.UUID
    status: str
    already_installed: bool = False
    owner_team_id: uuid.UUID | None = None
    registry_sourced: bool = False
    agents_granted: bool = False
    resolved_manifest: dict[str, Any] | None = None
    connector_checklist: list[dict[str, Any]] | None = None
    installed_entities: list[dict[str, Any]] | None = None
    runnable: bool = False
    readiness: ReadinessResponse | None = None
    # FAR-759: cheap update-available surfacing (full delta on the
    # ``.../update`` endpoint).
    update_available: bool = False
    available_version: str | None = None
    created_at: datetime

    model_config = {"from_attributes": True}


class CollectionInstallListResponse(BaseModel):
    items: list[CollectionInstallResponse]


class CollectionUninstallResponse(BaseModel):
    install_id: str
    deleted: list[dict[str, str]]
    detached: list[dict[str, str]]
    blocked: list[dict[str, str]] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Collection version-upgrade / "update available" flow (FAR-759)
# ---------------------------------------------------------------------------


class CollectionUpdateEntity(BaseModel):
    """One installed entity a delta entry maps to."""

    entity_type: str
    entity_id: uuid.UUID
    modified: bool


class CollectionDeltaEntry(BaseModel):
    """Per-pin delta entry, grouped under the entity type it affects."""

    entity_type: str
    slug: str | None
    from_version: str | None
    to_version: str | None
    change: Literal["added", "changed", "unchanged", "removed"]
    action: Literal["upgrade", "unchanged", "report", "manual"]
    entities: list[CollectionUpdateEntity] = Field(default_factory=list)


class CollectionUpdateDelta(BaseModel):
    # FAR-2971: checks are a pinnable entity type; the service returns an
    # ``checks`` bucket and it must survive the Pydantic dto (an undeclared
    # field is silently dropped from the update-preview API).
    schemas: list[CollectionDeltaEntry] = Field(default_factory=list)
    agents: list[CollectionDeltaEntry] = Field(default_factory=list)
    checks: list[CollectionDeltaEntry] = Field(default_factory=list)
    pipelines: list[CollectionDeltaEntry] = Field(default_factory=list)


class CollectionUpdateResponse(BaseModel):
    update_available: bool
    current_version: str | None
    available_version: str | None
    available_version_id: uuid.UUID | None
    delta: CollectionUpdateDelta | None = None
    warnings: list[str] = Field(default_factory=list)


class CollectionUpgradeReconciledItem(BaseModel):
    slug: str
    entity_type: str
    entity_id: str


class CollectionUpgradePreservedItem(BaseModel):
    slug: str
    entity_type: str
    entity_id: str
    reason: str = "modified"


class CollectionUpgradeReportedItem(BaseModel):
    slug: str
    change: str
    entity_type: str


class CollectionUpgradeResponse(BaseModel):
    install_id: str
    from_version: str | None
    to_version: str
    reconciled: list[CollectionUpgradeReconciledItem] = Field(default_factory=list)
    preserved: list[CollectionUpgradePreservedItem] = Field(default_factory=list)
    reported: list[CollectionUpgradeReportedItem] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


async def _update_info(session: AsyncSession, install: CollectionInstall) -> tuple[bool, str | None]:
    """Cheap update-available check for install responses (no full delta)."""
    collection = await session.get(LibraryPrimitive, install.collection_id)
    if collection is None:
        return False, None
    newer = await find_newer_version(session, install, collection)
    if newer is None:
        return False, None
    return True, newer.version


async def _load_installed_entities(
    session: AsyncSession,
    install_id: uuid.UUID,
) -> list[dict[str, Any]]:
    """Derive an install's entity list from the ``collection_install_entity`` child rows.

    FAR-1754: the child table is the SINGLE source of truth for "what this
    install wrote" — the same fact is no longer duplicated into a parent JSON
    column, so the API response can never diverge from what uninstall acts on.
    Ordered by the child table's primary key for a deterministic response.

    MUST be called INSIDE the endpoint's ``async with session.begin():`` block
    while the org RLS context is live. The child table's FORCE-RLS policy is
    parent-derived and FAILS CLOSED when ``app.organisation_id`` is unset
    (migration 0207's ``_ENTITY_ORG_SCOPE``); that GUC is set with
    ``set_config(..., is_local=true)`` — transaction-scoped — so a
    post-transaction call would silently see zero rows on Postgres. Callers
    thread the loaded list into :func:`_install_response`.
    """
    return await load_install_entities(session, install_id)


@dataclass(frozen=True)
class _InstallFacts:
    """The DB-derived facts every install response carries (FAR-1782)."""

    runnable: bool
    readiness: Readiness
    update_available: bool
    available_version: str | None


def _readiness_response(readiness: Readiness) -> ReadinessResponse:
    """Render a runnability verdict for the wire (FAR-2838)."""
    return ReadinessResponse(
        runnable=readiness.runnable,
        unmet=[ReadinessRequirementResponse(code=requirement.code, detail=requirement.detail) for requirement in readiness.unmet],
    )


async def _load_install_facts(session: AsyncSession, install: CollectionInstall) -> _InstallFacts:
    """Compute an install's runnability + update-availability facts.

    FAR-1782: EVERY read behind these facts is org-RLS'd — ``compute_readiness``
    touches ``model_backends`` and ``_update_info`` reads
    ``library_primitives`` — and the org GUC is set with
    ``set_config(..., is_local=true)``, i.e. it expires with the transaction
    that set it. This helper therefore MUST be called INSIDE the endpoint's
    ``async with session.begin():`` block, while :func:`_set_rls_context` is
    live: a post-transaction call silently sees zero rows on Postgres
    (``runnable`` always ``False``, ``update_available`` always ``None``) and
    never errors or logs. The response builder (:func:`_install_response`) is
    pure precisely so it cannot re-introduce that read.

    FAR-2838: the structured ``readiness`` verdict is derived alongside the
    flat ``runnable`` boolean. ``compute_readiness`` is read ONCE and
    ``runnable`` is its own ``runnable`` field, so the not-runnable path does
    not repeat the connector/model-backend reads (a runnable install has, by
    definition, nothing unmet).
    """
    readiness = await compute_readiness(session, install.install_id)
    runnable = readiness.runnable
    update_available, available_version = await _update_info(session, install)
    return _InstallFacts(
        runnable=runnable,
        readiness=readiness,
        update_available=update_available,
        available_version=available_version,
    )


def _install_response(
    install: CollectionInstall,
    installed_entities: list[dict[str, Any]],
    facts: _InstallFacts,
    *,
    already_installed: bool = False,
) -> CollectionInstallResponse:
    """Build the standard install response (runnability + update surfacing).

    Pure builder: ``installed_entities`` and ``facts`` are both derived by the
    CALLER inside the endpoint's org-RLS transaction (via
    :func:`_load_installed_entities` / :func:`_load_install_facts`) and
    threaded in — the entity/model-backend/primitive tables' fail-closed RLS
    policies hide every row from a post-transaction query, so deriving any of
    them here would silently return zero rows / ``False`` on Postgres
    (FAR-1754, FAR-1782).
    """
    return CollectionInstallResponse(
        install_id=install.install_id,
        collection_id=install.collection_id,
        collection_version=install.collection_version,
        organisation_id=install.organisation_id,
        # A repeat install is reported distinctly without changing the stored
        # status: the provenance row stays "installed", the response says
        # "already_installed" (FAR-2883).
        status=install.status,
        already_installed=already_installed,
        owner_team_id=install.owner_team_id,
        registry_sourced=install.registry_sourced,
        agents_granted=install.agents_granted,
        resolved_manifest=install.resolved_manifest,
        connector_checklist=install.connector_checklist,
        installed_entities=installed_entities,
        runnable=facts.runnable,
        readiness=_readiness_response(facts.readiness),
        update_available=facts.update_available,
        available_version=facts.available_version,
        created_at=install.created_at,
    )


async def _install_collection_in_transaction(
    session: AsyncSession,
    principal: TenantPrincipal,
    org_id: uuid.UUID,
    primitive_id: uuid.UUID,
    tier_backend_mapping: dict[str, str] | None = None,
    licence_gate_baseline: dict[str, Any] | None = None,
) -> tuple[CollectionInstall, bool, list[dict[str, Any]], _InstallFacts]:
    """Install a collection and run the post-install gates in one transaction.

    Extracted from :func:`install_collection_endpoint` so the route keeps a
    flat failure-mapping ``except`` chain while the transaction body — the
    connector-team gate, the RLS-scoped entity load and the RLS-scoped
    response facts — stays in one place.

    ``tier_backend_mapping`` is the caller's optional install-time tier →
    backend binding (FAR-2958), validated and stored by the install service
    inside this transaction with the rest of the install.

    ``licence_gate_baseline`` is the caller's EXPLICIT baseline acceptance
    (FAR-2935); ``None`` means no acceptance and the gate fails closed.
    """
    async with session.begin():
        await _set_rls_context(session, principal)
        result = await install_collection(
            session,
            org_id=org_id,
            created_by=principal.account_id,
            collection_id=primitive_id,
            tier_backend_mapping=tier_backend_mapping,
            licence_gate_baseline=licence_gate_baseline,
            viewer_team_id=getattr(principal, "team_id", None),
            secret_use_allowed=_secret_use_allowed(principal),
            secret_use_actor=actor_from_principal(principal),
        )
        install = result.install
        # FAR-1515 MAJOR 4: a collection install materialises the same
        # rewired graph as a workflow import — run the same connector-team
        # gate. FAR-2883: the install now carries its resolved owner team
        # (stamped from the source collection or an explicit assignment), so
        # the gate is judged against it rather than the old always-None.
        # Rolls the whole install back with the import it guards. The
        # freshly-created pipeline is read back inside the same transaction; a
        # manifest without a pipeline id (test doubles, partial provenance) has
        # nothing to gate.
        installed_pipeline_id = (install.resolved_manifest or {}).get("pipeline_id")
        if installed_pipeline_id:
            # The manifest is SERVER data written by the install itself, so
            # a malformed id is a server-side defect, not caller input.
            # Parse it HERE (its own try/except) rather than letting the
            # bundle-validation ``except ValueError`` arm below remap it:
            # that arm exists for invalid *caller* bundles, and answering a
            # corrupt manifest with a 422 would blame the caller for a 500.
            # str() accepts both the real str id and a UUID instance.
            try:
                installed_pipeline_uuid = uuid.UUID(str(installed_pipeline_id))
            except ValueError:
                _log.exception(
                    "install_collection_endpoint: resolved manifest carries a malformed pipeline_id %r",
                    installed_pipeline_id,
                )
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail="Collection install manifest is corrupt: pipeline_id is not a valid UUID.",
                ) from None
            installed_pipeline = await get_pipeline(session, installed_pipeline_uuid, organisation_id=org_id)
            await _enforce_imported_connector_team_gate(
                session,
                org_id=org_id,
                owner_team_id=install.owner_team_id,
                bindings=(extract_connector_bindings(list(installed_pipeline.graph_nodes_json or [])) if installed_pipeline is not None else []),
            )
        # FAR-1754: load the entity list while the org RLS context is
        # still live — the child table's policy fails CLOSED outside the
        # transaction, so a post-transaction load would silently return [].
        installed_entities = await _load_installed_entities(session, install.install_id)
        # FAR-1782: same rule for the runnability / update-available reads —
        # they touch org-RLS'd tables and must be evaluated in this
        # transaction, never after it.
        facts = await _load_install_facts(session, install)
    return install, result.already_installed, installed_entities, facts


def _licence_gate_baseline_from_request(payload: CollectionInstallRequest | None) -> dict[str, Any] | None:
    """Build the service's baseline acceptance from the EXPLICIT request flag.

    No flag -> None (no baseline; the gate fails closed). Only
    ``accept_licence_gate_baseline is True`` produces a config, and the request
    model has already refused that flag without a manifest snapshot. The owner is
    never taken from the body: the service resolves the install's ``created_by``
    (the authenticated operator) to a real human account.
    """
    if payload is None or payload.accept_licence_gate_baseline is not True:
        return None
    assert payload.licence_gate_manifests is not None  # model validator guarantees this
    return {
        "accepted": True,
        "manifests": payload.licence_gate_manifests,
        "licence_inventory": payload.licence_gate_licence_inventory,
        "reason": payload.licence_gate_baseline_reason or "Accepted by the installing operator at install time",
        "expires_at": payload.licence_gate_baseline_expires_at,
    }


@router.post(
    "/collections/{primitive_id}/install",
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(audited("library_collection_installed", "library_collection", principal_dep=get_current_tenant_user))],
)
@handle_db_errors("library.install_collection_endpoint")
async def install_collection_endpoint(
    primitive_id: uuid.UUID,
    request: Request,
    response: Response,
    payload: CollectionInstallRequest | None = None,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_PERMISSION_PIPELINE_CREATE),
) -> CollectionInstallResponse:
    """Install a published collection into the organisation.

    Requires the AND union of: library.copy + schema.create + agent.create +
    pipeline.create (all resolve to 'operator' role).

    An optional body binds one model backend per review tier for an entry that
    ships the risk-tiered review content (entry 2); the mapping is stored on
    the install record and a partial one makes the install report NOT READY
    naming the unbound tier.

    The body may also carry the licence gate entry's EXPLICIT baseline
    acceptance (FAR-2935). The baseline is captured only when the authenticated
    operator sets ``accept_licence_gate_baseline`` true (with the manifest
    snapshot being accepted); false or omitted writes no baseline and the gate
    fails closed on existing violations. The baseline owner is the
    authenticated operator, never a value from the body.
    """
    org_id = _require_organisation_id(principal)
    # FAR-2839: deliberately NOT gated by ``library_collection``. That flag is
    # AUTHORING-ONLY: a shipped, already-published collection must be
    # installable on a default organisation, so install stays ungated.
    tier_backend_mapping = payload.tier_backend_mapping if payload is not None else None
    licence_gate_baseline = _licence_gate_baseline_from_request(payload)
    try:
        install, already_installed, installed_entities, facts = await _install_collection_in_transaction(
            session,
            principal,
            org_id,
            primitive_id,
            tier_backend_mapping,
            licence_gate_baseline,
        )
    except PermissionDenied as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=str(exc),
        ) from None
    except GitContentRefError as exc:
        _log.warning("install_collection_endpoint: unpinned git-content agent prompt rejected: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from None
    except CollectionNotPublishedError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from None
    except PinResolutionError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from None
    except CollectionInstallError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from None
    except TierBackendMappingError as exc:
        # FAR-2958: the supplied tier → backend mapping is caller input (an
        # unknown tier, or a blank backend id). Refuse it naming the fault
        # instead of letting the generic ValueError arm below describe it as an
        # invalid BUNDLE, which it is not.
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from None
    except ValueError as exc:
        # FAR-1846: a collection install materialises a bundle through
        # ``materialize_import`` (``core/library_service/install.py``), so the
        # same invalid-bundle ``ValueError`` rejections (unsupported format
        # version, sandbox-only fields on a non-sandbox node) reach this route.
        # Map them to 422 naming the offending node/field instead of letting
        # the shared ``handle_db_errors`` backstop answer a generic 500.
        # ``CollectionInstallError`` and ``GitContentRefError`` (ValueError
        # subclass) have their own arms above; ``pydantic.ValidationError``
        # keeps its established mapping in the shared backstop.
        if isinstance(exc, ValidationError):
            raise
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from None
    except IntegrityError:
        _log.exception("library.install_collection_endpoint")
        raise _conflict_error() from None
    except ProgrammingError:
        _log.exception("library.install_collection_endpoint")
        raise _not_implemented_error() from None
    except SQLAlchemyError:
        _log.exception("library.install_collection_endpoint: SQLAlchemyError")
        raise _unavailable_error() from None

    if already_installed:
        # FAR-2883: a repeat install wrote nothing, so answer 200 with the
        # boolean marker instead of 201 Created, and do not record a "created"
        # success event (the audited dependency still records failures).
        request.state.audit_no_change = True
        response.status_code = status.HTTP_200_OK

    # Compute runnability on read + update-available surfacing (FAR-759); both
    # were derived inside the transaction above (FAR-1782).
    return _install_response(install, installed_entities, facts, already_installed=already_installed)


@router.post(
    "/collections/batch-install",
    status_code=status.HTTP_200_OK,
    dependencies=[Depends(audited("library_collections_batch_installed", "library_collection", principal_dep=get_current_tenant_user))],
)
@handle_db_errors("library.install_collection_batch_endpoint")
async def install_collection_batch_endpoint(
    req: CollectionInstallBatchRequest,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_PERMISSION_PIPELINE_CREATE),
) -> CollectionInstallBatchResponse:
    """Install several library bundles independently and report one outcome each (FAR-2883).

    The production caller of :func:`install_collection_batch` (the same
    primitive the UI and MCP will share). Each bundle runs in its own savepoint,
    so an already-installed or failing bundle never aborts the others. The
    response carries one item per requested collection in request order:
    ``installed``, ``already_installed`` (with the existing install id) or
    ``failed`` with a reason, plus pending connector prerequisites.
    """
    org_id = _require_organisation_id(principal)
    try:
        async with session.begin():
            await _set_rls_context(session, principal)
            if req.owner_team_id is not None:
                # An explicit batch assignment is caller input: enforce the same
                # create-path team gate every other team-owned resource uses.
                await validate_owner_team_for_create(session, principal, req.owner_team_id)
            results = await install_collection_batch(
                session,
                org_id,
                principal.account_id,
                req.collection_ids,
                owner_team_id=req.owner_team_id,
                viewer_team_id=getattr(principal, "team_id", None),
                secret_use_allowed=_secret_use_allowed(principal),
                secret_use_actor=actor_from_principal(principal),
            )
    except PermissionDenied as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=str(exc),
        ) from None

    return CollectionInstallBatchResponse(
        items=[
            CollectionInstallBatchItemResponse(
                collection_id=item.collection_id,
                outcome=cast("Literal['installed', 'already_installed', 'failed']", item.outcome),
                install_id=item.install.install_id if item.install is not None else None,
                owner_team_id=item.install.owner_team_id if item.install is not None else None,
                reason=item.reason,
                pending_prerequisites=item.pending_prerequisites or [],
            )
            for item in results
        ]
    )


# ---------------------------------------------------------------------------
# Onboarding: materialise the selected library item into a real pipeline
# (FAR-2838)
# ---------------------------------------------------------------------------


class OnboardingPipelineRequest(BaseModel):
    """The pipeline the onboarding wizard asks for."""

    name: str = Field(..., min_length=1, max_length=255)
    description: str | None = Field(default=None, max_length=2000)
    # FAR-2973: the first-run install of an entry that ships the risk-tiered
    # review content (entry 2) carries the operator's tier → backend binding, so
    # the pipeline the wizard materialises is ready rather than landing with
    # every review tier unbound. Optional for every other entry; a partial
    # mapping is accepted and reported by readiness naming each unbound tier.
    tier_backend_mapping: dict[str, str] | None = Field(
        default=None,
        description=_TIER_BACKEND_MAPPING_DESCRIPTION,
    )
    model_backend_id: uuid.UUID | None = Field(
        default=None,
        description="The organisation's active model backend id selected in the onboarding model step.",
    )


class OnboardingPipelineResponse(BaseModel):
    """The materialised pipeline an onboarding install produced.

    ``already_installed`` is True when the same primitive version was already
    installed (the response then describes that install and nothing new was
    created). ``readiness`` names every requirement still missing before the
    pipeline can run.
    """

    pipeline_id: uuid.UUID
    pipeline_name: str
    primitive_id: uuid.UUID
    bundle_version: str | None
    already_installed: bool
    installed_entities: list[dict[str, Any]]
    readiness: ReadinessResponse
    connector_checklist: list[dict[str, Any]] | None = None
    warnings: list[str] = Field(default_factory=list)


@dataclass(frozen=True)
class _OnboardingInstall:
    """Everything an onboarding response needs, derived inside the transaction."""

    install: CollectionInstall
    already_installed: bool
    pipeline_id: uuid.UUID
    pipeline_name: str
    installed_entities: list[dict[str, Any]]
    readiness: Readiness
    model_backend_bound: bool = False


def _onboarding_pipeline_id(installed_entities: list[dict[str, Any]]) -> uuid.UUID:
    """Return the pipeline entity id from an install's entity list, or raise 500.

    The ``collection_install_entity`` child rows are written by the install
    itself, so a missing pipeline row is a server-side defect (never caller
    input) and answers 500 rather than blaming the request.
    """
    pipeline_entity = next((entity for entity in installed_entities if entity.get("entity_type") == "pipeline"), None)
    if pipeline_entity is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Onboarding install recorded no pipeline entity; the materialised bundle produced no pipeline.",
        )
    # ``entity_id`` is a UUID column rendered as a string by
    # ``_load_installed_entities``, so this parse cannot fail for a real row.
    return uuid.UUID(str(pipeline_entity["entity_id"]))


def _onboarding_prior_binding(manifest: dict[str, Any]) -> tuple[set[str], str | None]:
    prior_binding = manifest.get("onboarding_model_backend")
    prior = prior_binding if isinstance(prior_binding, dict) else {}
    raw_bound = prior.get("bound_agent_ids")
    prior_bound = {value for value in raw_bound if isinstance(value, str)} if isinstance(raw_bound, list) else set()
    prior_backend_raw = prior.get("model_backend_id")
    prior_backend_id = str(prior_backend_raw) if prior_backend_raw is not None else None
    return prior_bound, prior_backend_id


def _installed_agent_id(entity: dict[str, Any]) -> uuid.UUID | None:
    if entity.get("entity_type") != "agent":
        return None
    try:
        return uuid.UUID(str(entity.get("entity_id")))
    except (TypeError, ValueError):
        return None


async def _bind_installed_agent_model_backend(
    session: AsyncSession,
    entity: dict[str, Any],
    *,
    org_id: uuid.UUID,
    prior_bound: set[str],
    prior_backend_id: str | None,
    model_backend_id: uuid.UUID,
    target_backend_key: str,
) -> str | None:
    agent_id = _installed_agent_id(entity)
    if agent_id is None:
        return None
    agent = await get_agent(session, agent_id)
    if agent is None or agent.organisation_id != org_id:
        return None
    agent_key = str(agent_id)
    current_backend_id = str(agent.model_backend_id) if agent.model_backend_id is not None else None
    eligible = current_backend_id is None or (agent_key in prior_bound and current_backend_id == prior_backend_id)
    if not eligible or current_backend_id == target_backend_key:
        return None
    agent.model_backend_id = model_backend_id
    await append_published_version(session, agent, source="authored")
    return agent_key


async def _bind_installed_agents_model_backend(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    install: CollectionInstall,
    installed_entities: list[dict[str, Any]],
    model_backend_id: uuid.UUID,
) -> bool:
    manifest = dict(install.resolved_manifest or {})
    prior_bound, prior_backend_id = _onboarding_prior_binding(manifest)
    target_backend_key = str(model_backend_id)
    bound_ids: set[str] = set()
    for entity in installed_entities:
        agent_key = await _bind_installed_agent_model_backend(
            session,
            entity,
            org_id=org_id,
            prior_bound=prior_bound,
            prior_backend_id=prior_backend_id,
            model_backend_id=model_backend_id,
            target_backend_key=target_backend_key,
        )
        if agent_key is not None:
            bound_ids.add(agent_key)
    if not bound_ids:
        return False
    manifest["onboarding_model_backend"] = {
        "model_backend_id": target_backend_key,
        "bound_agent_ids": sorted(prior_bound | bound_ids),
    }
    install.resolved_manifest = manifest
    await session.flush()
    return True


async def _install_onboarding_pipeline_in_transaction(
    session: AsyncSession,
    principal: TenantPrincipal,
    org_id: uuid.UUID,
    primitive_id: uuid.UUID,
    req: OnboardingPipelineRequest,
) -> _OnboardingInstall:
    """Install the selected library item and derive its response facts in one transaction.

    Same RLS rule as the collection install: every read (entity child rows,
    readiness, the freshly created pipeline) happens INSIDE the org-scoped
    transaction, because the org GUC is transaction-scoped and the fail-closed
    RLS policies hide every row from a post-transaction read.
    """
    async with session.begin():
        await _set_rls_context(session, principal)
        selected_backend: ModelBackend | None = None
        if req.model_backend_id is not None:
            selected_backend = await _validate_selected_model_backend(
                session,
                org_id=org_id,
                model_backend_id=req.model_backend_id,
                caller_team_id=getattr(principal, "team_id", None),
            )
        # FAR-2839: a ``library_collection`` install is CONSUMPTION, so it is
        # deliberately UNGATED for exactly the same reason the collection
        # install / uninstall / update-preview / upgrade routes are: the
        # onboarding wizard lists shipped collections as installable, and a
        # default organisation must be able to materialise one into a real
        # pipeline. ``pipeline_template`` and the legacy ``workflow`` are
        # likewise ungated.
        result = await install_library_item(
            session,
            org_id=org_id,
            created_by=principal.account_id,
            primitive_id=primitive_id,
            pipeline_name=req.name,
            pipeline_description=req.description,
            tier_backend_mapping=req.tier_backend_mapping,
            viewer_team_id=getattr(principal, "team_id", None),
            secret_use_allowed=_secret_use_allowed(principal),
            secret_use_actor=actor_from_principal(principal),
        )
        install = result.install
        if selected_backend is not None:
            _enforce_selected_model_backend_team(selected_backend, install.owner_team_id)
        installed_entities = await _load_installed_entities(session, install.install_id)
        model_backend_bound = False
        if req.model_backend_id is not None:
            model_backend_bound = await _bind_installed_agents_model_backend(
                session,
                org_id=org_id,
                install=install,
                installed_entities=installed_entities,
                model_backend_id=req.model_backend_id,
            )
        readiness = await compute_readiness(session, install.install_id)
        pipeline_id = _onboarding_pipeline_id(installed_entities)
        pipeline = await get_pipeline(session, pipeline_id, organisation_id=org_id)
        if pipeline is None:
            # MINOR 6: the pipeline entity behind this install can no longer be
            # loaded as a live pipeline (it was soft-deleted). Reusing the
            # install would hand back a dead pipeline id under a harmless-looking
            # name fallback, so refuse it clearly instead.
            raise CollectionInstallError("The installed pipeline for this bundle has been deleted; uninstall the collection and reinstall it")
        # FAR-1515 MAJOR 4 parity with the collection install: the just
        # materialised graph runs the same connector-team gate. FAR-2883: the
        # gate judges the install's resolved owner team, not the old always-None.
        # A rolled-back install is the correct outcome for a team-private
        # connector binding.
        await _enforce_imported_connector_team_gate(
            session,
            org_id=org_id,
            owner_team_id=install.owner_team_id,
            bindings=extract_connector_bindings(list(pipeline.graph_nodes_json or [])),
        )
    return _OnboardingInstall(
        install=install,
        already_installed=result.already_installed,
        pipeline_id=pipeline_id,
        pipeline_name=pipeline.name,
        installed_entities=installed_entities,
        readiness=readiness,
        model_backend_bound=model_backend_bound,
    )


def _onboarding_pipeline_http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, ValidationError):
        raise exc
    if isinstance(exc, PermissionDenied):
        return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    if isinstance(exc, GitContentRefError):
        _log.warning("onboarding_pipeline_endpoint: unpinned git-content agent prompt rejected: %s", exc)
        return HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))
    if isinstance(exc, CollectionNotPublishedError):
        return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    if isinstance(exc, (CollectionInstallError, TierBackendMappingError, ValueError)):
        return HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))
    if isinstance(exc, IntegrityError):
        _log.exception(_CODE_LIBRARY_ONBOARDING_PIPELINE)
        return _conflict_error()
    if isinstance(exc, ProgrammingError):
        _log.exception(_CODE_LIBRARY_ONBOARDING_PIPELINE)
        return _not_implemented_error()
    if isinstance(exc, SQLAlchemyError):
        raise_session_contract_error(exc, _CODE_LIBRARY_ONBOARDING_PIPELINE)
        _log.exception("library.onboarding_pipeline_endpoint: SQLAlchemyError")
        return _unavailable_error()
    raise exc


@router.post(
    "/{primitive_id}/onboarding-pipeline",
    status_code=status.HTTP_201_CREATED,
    responses={
        status.HTTP_200_OK: {
            "model": OnboardingPipelineResponse,
            "description": "The same primitive version was already installed; nothing was created (``already_installed`` is true).",
        }
    },
    dependencies=[Depends(audited("library_onboarding_pipeline_created", "library_primitive", principal_dep=get_current_tenant_user))],
)
@handle_db_errors(_CODE_LIBRARY_ONBOARDING_PIPELINE)
async def onboarding_pipeline_endpoint(
    primitive_id: uuid.UUID,
    req: OnboardingPipelineRequest,
    request: Request,
    response: Response,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_PERMISSION_PIPELINE_CREATE),
) -> OnboardingPipelineResponse:
    """Materialise a library item into a real, runnable pipeline (FAR-2838).

    The onboarding wizard's "create my pipeline" step. Instead of POSTing a
    name and description to the pipelines API (which produced an EMPTY
    pipeline), it drives the existing library materialiser over the selected
    item — a ``library_collection``, a ``pipeline_template`` or a legacy
    ``workflow`` — so the first pipeline an operator gets has a real graph.

    Idempotent per (organisation, item, version): a repeat call with the same
    version answers 200 with ``already_installed`` and creates nothing; a
    different installed version answers 422 directing the caller to the
    collection upgrade flow.

    A ``library_collection`` install is CONSUMPTION and is therefore ungated,
    like the collection install / uninstall / update-preview / upgrade routes:
    any shipped collection installs on a default organisation. A
    ``pipeline_template`` or a legacy ``workflow`` is likewise ungated.
    """
    org_id = _require_organisation_id(principal)
    try:
        result = await _install_onboarding_pipeline_in_transaction(
            session,
            principal,
            org_id,
            primitive_id,
            req,
        )
    except Exception as exc:
        raise _onboarding_pipeline_http_error(exc) from None

    if result.already_installed:
        if not result.model_backend_bound:
            request.state.audit_no_change = True
        response.status_code = status.HTTP_200_OK

    return OnboardingPipelineResponse(
        pipeline_id=result.pipeline_id,
        pipeline_name=result.pipeline_name,
        primitive_id=primitive_id,
        bundle_version=result.install.collection_version,
        already_installed=result.already_installed,
        installed_entities=result.installed_entities,
        readiness=_readiness_response(result.readiness),
        connector_checklist=result.install.connector_checklist,
        warnings=list((result.install.resolved_manifest or {}).get("warnings") or []),
    )


@router.post(
    "/collections/{primitive_id}/uninstall",
    status_code=status.HTTP_200_OK,
    dependencies=[Depends(audited("library_collection_uninstalled", "library_collection", principal_dep=get_current_tenant_user))],
)
@handle_db_errors("library.uninstall_collection_endpoint")
async def uninstall_collection_endpoint(
    primitive_id: uuid.UUID,
    req: CollectionUninstallRequest,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_LIBRARY_MANAGE),
) -> CollectionUninstallResponse:
    """Uninstall a collection, removing or detaching entities as appropriate.

    Modified entities (whose provenance was already cleared by the user) are
    detached rather than deleted.
    """
    org_id = _require_organisation_id(principal)
    # FAR-2839: deliberately NOT gated by ``library_collection`` — removing an
    # installed collection must work on a default organisation for the same
    # reason install does (the flag gates AUTHORING a bespoke collection).
    try:
        async with session.begin():
            await _set_rls_context(session, principal)
            # FAR-2883: uninstall is install-scoped, so the same team boundary
            # as the read routes applies before anything is removed.
            await _resolve_visible_install(
                session,
                principal,
                req.install_id,
                org_id=org_id,
            )
            result = await uninstall_collection(
                session,
                org_id=org_id,
                install_id=req.install_id,
                collection_id=primitive_id,
            )
    except InstallNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from None
    except UninstallError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from None
    except IntegrityError:
        _log.exception("library.uninstall_collection_endpoint")
        raise _conflict_error() from None
    except ProgrammingError:
        _log.exception("library.uninstall_collection_endpoint")
        raise _not_implemented_error() from None
    except SQLAlchemyError:
        _log.exception("library.uninstall_collection_endpoint: SQLAlchemyError")
        raise _unavailable_error() from None

    return CollectionUninstallResponse(
        install_id=result["install_id"],
        deleted=result["deleted"],
        detached=result["detached"],
        blocked=result.get("blocked", []),
    )


@router.get(
    "/collections/{primitive_id}/installs",
)
@handle_db_errors("library.list_collection_installs_endpoint")
async def list_collection_installs_endpoint(
    primitive_id: uuid.UUID,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_LIBRARY_SEARCH),
) -> CollectionInstallListResponse:
    """List install records for a collection."""
    org_id = _require_organisation_id(principal)
    try:
        async with session.begin():
            await _set_rls_context(session, principal)
            from farna.db.models.collection_install import CollectionInstall

            stmt = (
                select(CollectionInstall)
                .where(
                    CollectionInstall.collection_id == primitive_id,
                    CollectionInstall.organisation_id == org_id,
                )
                .order_by(CollectionInstall.created_at.desc())
            )
            installs = list((await session.execute(stmt)).scalars())
            # FAR-2883: a team-visible install is only listed to a caller whose
            # credential may see that team. The team predicate is evaluated here
            # (not in SQL) so an org-level row stays visible to every team.
            installs = [install for install in installs if _install_visible_to(install, principal)]
            # FAR-1754: load each install's entity list while the org RLS
            # context is still live (the child policy fails closed outside
            # the transaction) — one query per install, mirroring the
            # per-install response build below.
            entities_by_install: dict[uuid.UUID, list[dict[str, Any]]] = {install.install_id: await _load_installed_entities(session, install.install_id) for install in installs}
            # FAR-1782: the runnability / update-available reads are org-RLS'd
            # too, so they are evaluated here, inside the same transaction.
            facts_by_install: dict[uuid.UUID, _InstallFacts] = {install.install_id: await _load_install_facts(session, install) for install in installs}
    except ProgrammingError:
        _log.exception("library.list_collection_installs_endpoint")
        raise _not_implemented_error() from None
    except SQLAlchemyError:
        _log.exception("library.list_collection_installs_endpoint: SQLAlchemyError")
        raise _unavailable_error() from None

    items: list[CollectionInstallResponse] = [_install_response(install, entities_by_install[install.install_id], facts_by_install[install.install_id]) for install in installs]

    return CollectionInstallListResponse(items=items)


# ---------------------------------------------------------------------------
# Registry execution gate — grant access (FAR-764 / ADR 032 D2)
# ---------------------------------------------------------------------------


@router.post(
    "/collections/{primitive_id}/installs/{install_id}/grant",
    status_code=status.HTTP_200_OK,
    dependencies=[Depends(audited("collection_agents_granted", "library_collection", principal_dep=get_current_tenant_user))],
)
@handle_db_errors("library.grant_collection_agents_endpoint")
async def grant_collection_agents_endpoint(
    primitive_id: uuid.UUID,
    install_id: uuid.UUID,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_LIBRARY_MANAGE),
) -> CollectionInstallResponse:
    """Grant tool/connector access for registry-sourced collection agents.

    Flips ``agents_granted`` on the install record.  Only applies to
    registry-sourced installs; raises 400 for non-registry installs.
    Idempotent: granting an already-granted install returns the record as-is.
    """
    org_id = _require_organisation_id(principal)
    try:
        async with session.begin():
            await _set_rls_context(session, principal)
            # FAR-2883: installing/granting is install-scoped; enforce the team
            # boundary before the service flips any state.
            await _resolve_visible_install(
                session,
                principal,
                install_id,
                org_id=org_id,
            )
            install = await grant_collection_agents(
                session,
                org_id=org_id,
                install_id=install_id,
            )
            # FAR-1754: load the entity list while the org RLS context is
            # still live (the child policy fails closed outside the
            # transaction); thread it into the response below.
            installed_entities = await _load_installed_entities(session, install.install_id)
            # FAR-1782: the runnability / update-available reads are org-RLS'd
            # as well, so they are evaluated in this same transaction.
            facts = await _load_install_facts(session, install)
    except GrantInstallNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from None
    except AlreadyGrantedError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from None
    except GrantError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from None
    except IntegrityError:
        _log.exception("library.grant_collection_agents_endpoint")
        raise _conflict_error() from None
    except ProgrammingError:
        _log.exception("library.grant_collection_agents_endpoint")
        raise _not_implemented_error() from None
    except SQLAlchemyError:
        _log.exception("library.grant_collection_agents_endpoint: SQLAlchemyError")
        raise _unavailable_error() from None

    return _install_response(install, installed_entities, facts)


@router.get(
    "/collections/{primitive_id}/installs/{install_id}",
)
@handle_db_errors("library.get_collection_install_endpoint")
async def get_collection_install_endpoint(
    primitive_id: uuid.UUID,
    install_id: uuid.UUID,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_LIBRARY_SEARCH),
) -> CollectionInstallResponse:
    """Get a single install record for a collection."""
    org_id = _require_organisation_id(principal)
    try:
        async with session.begin():
            await _set_rls_context(session, principal)
            # The shared resolver owns the absent / soft-deleted / foreign-org /
            # wrong-collection / team-boundary checks, all answered as one 404.
            install = await _resolve_visible_install(
                session,
                principal,
                install_id,
                org_id=org_id,
                collection_id=primitive_id,
            )
            # FAR-1754: load the entity list while the org RLS context is
            # still live (the child policy fails closed outside the
            # transaction); thread it into the response below.
            installed_entities = await _load_installed_entities(session, install.install_id)
            # FAR-1782: the runnability / update-available reads are org-RLS'd
            # as well, so they are evaluated in this same transaction.
            facts = await _load_install_facts(session, install)
    except HTTPException:
        raise
    except ProgrammingError:
        _log.exception("library.get_collection_install_endpoint")
        raise _not_implemented_error() from None
    except SQLAlchemyError:
        _log.exception("library.get_collection_install_endpoint: SQLAlchemyError")
        raise _unavailable_error() from None

    return _install_response(install, installed_entities, facts)


@router.patch(
    "/collections/{primitive_id}/installs/{install_id}/tier-backend-mapping",
    status_code=status.HTTP_200_OK,
    dependencies=[Depends(audited("library_collection_tier_mapping_set", "library_collection", principal_dep=get_current_tenant_user))],
)
@handle_db_errors("library.set_install_tier_backend_mapping_endpoint")
async def set_install_tier_backend_mapping_endpoint(
    primitive_id: uuid.UUID,
    install_id: uuid.UUID,
    req: CollectionTierBackendMappingRequest,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_LIBRARY_MANAGE),
) -> CollectionInstallResponse:
    """Complete an existing install's tier → backend mapping without uninstalling.

    The remedy for an install whose review tiers are not all bound: the operator
    supplies one of the organisation's model backends per review tier and the
    install record is updated in place, so the readiness verdict flips from NOT
    READY (``tier_backend.unmapped``) to runnable without uninstalling the
    materialised pipeline and its entities.

    The body REPLACES the stored mapping, so a tier omitted here becomes unbound
    and the readiness report names it. An install whose entry does not declare a
    mapping step is refused (400) rather than acquiring a requirement the entry
    never shipped; an unknown tier or blank backend id is refused with 422.
    """
    org_id = _require_organisation_id(principal)
    # FAR-2839: completing an install's configuration is CONSUMPTION, like
    # install / grant / upgrade, so it is never gated by the authoring flag.
    try:
        async with session.begin():
            await _set_rls_context(session, principal)
            # FAR-2883: completing an install's configuration is install-scoped,
            # so the SAME team boundary the read/install/uninstall routes apply
            # runs before the mapping is rewritten. The service below still
            # validates org + collection; this resolves the owner-team boundary
            # (and absent/soft-deleted) as one 404 so a team-bound credential
            # outside the owner team cannot read or rewrite another team's
            # mapping.
            await _resolve_visible_install(
                session,
                principal,
                install_id,
                org_id=org_id,
            )
            install = await set_install_tier_backend_mapping(
                session,
                org_id=org_id,
                install_id=install_id,
                collection_id=primitive_id,
                tier_backend_mapping=req.tier_backend_mapping,
            )
            # Load the entity list and the freshness facts while the org RLS
            # context is live (FAR-1754 / FAR-1782), so the response reflects
            # the readiness the patch just produced.
            installed_entities = await _load_installed_entities(session, install.install_id)
            facts = await _load_install_facts(session, install)
    except InstallTierBackendMappingNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from None
    except TierBackendMappingNotApplicableError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from None
    except TierBackendMappingError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from None
    except IntegrityError:
        _log.exception("library.set_install_tier_backend_mapping_endpoint")
        raise _conflict_error() from None
    except ProgrammingError:
        _log.exception("library.set_install_tier_backend_mapping_endpoint")
        raise _not_implemented_error() from None
    except SQLAlchemyError:
        _log.exception("library.set_install_tier_backend_mapping_endpoint: SQLAlchemyError")
        raise _unavailable_error() from None

    return _install_response(install, installed_entities, facts)


# ---------------------------------------------------------------------------
# Collection version-upgrade endpoints (FAR-759)
# ---------------------------------------------------------------------------


@router.post(
    "/collections/{primitive_id}/versions",
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(audited("library_collection_version_created", "library_collection", principal_dep=get_current_tenant_user))],
)
@handle_db_errors("library.create_collection_version_endpoint")
async def create_collection_version_endpoint(
    primitive_id: uuid.UUID,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_LIBRARY_WRITE),
) -> CollectionResponse:
    """Create the next draft version of a published, org-owned collection.

    Copies the manifest pins and links both rows through ``version_group_id``
    (the library's existing version machinery). The draft must then be
    published via the existing publish endpoint, which back-propagates
    ``update_available_version_id`` to installed orgs (FAR-759).
    """
    org_id = _require_organisation_id(principal)
    await _require_library_collection_flag(org_id)
    try:
        async with session.begin():
            await _set_rls_context(session, principal)
            prim = await get_primitive(session, org_id, primitive_id)
            if prim is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Primitive {primitive_id} not found",
                )
            if prim.primitive_type != "library_collection":
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Not a collection primitive",
                )
            if prim.organisation_id != org_id:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Only org-owned collections can be versioned",
                )
            if prim.status != "published":
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Cannot version a collection with status '{prim.status}'",
                )

            # One draft sibling at a time — publish it before versioning again.
            draft_stmt = select(LibraryPrimitive).where(
                LibraryPrimitive.organisation_id == org_id,
                LibraryPrimitive.primitive_type == "library_collection",
                LibraryPrimitive.slug == prim.slug,
                LibraryPrimitive.status == "draft",
                LibraryPrimitive.deleted_at.is_(None),
            )
            if (await session.execute(draft_stmt)).scalars().first() is not None:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Collection '{prim.slug}' already has a draft version — publish it before creating another",
                )

            # Seed the version group on the current row when missing, so both
            # rows link through version_group_id (library version machinery).
            group_id = prim.version_group_id or prim.id
            if prim.version_group_id is None:
                prim.version_group_id = group_id

            new_prim = LibraryPrimitive(
                organisation_id=org_id,
                source=prim.source,
                primitive_type="library_collection",
                name=prim.name,
                slug=prim.slug,
                description=prim.description,
                author=prim.author,
                version=_bump_version(prim.version),
                tags=list(prim.tags) if prim.tags else [],
                content_json=copy.deepcopy(prim.content_json or {}),
                source_url=None,
                forked_from=None,
                checksum=None,
                ed25519_signature=None,
                verified=None,
                download_count=None,
                average_rating=None,
                review_count=None,
                owner_team_id=prim.owner_team_id,
                visibility=prim.visibility,
                account_id=prim.account_id,
                auto_update=prim.auto_update,
                tier=prim.tier,
                status="draft",
                version_group_id=group_id,
                manifest_pins=copy.deepcopy(prim.manifest_pins or []),
            )
            session.add(new_prim)
            await session.flush()
    except HTTPException:
        raise
    except IntegrityError:
        _log.exception("library.create_collection_version_endpoint")
        raise _conflict_error() from None
    except ProgrammingError:
        _log.exception("library.create_collection_version_endpoint")
        raise _not_implemented_error() from None
    except SQLAlchemyError:
        _log.exception("create_collection_version_endpoint: SQLAlchemyError")
        raise _unavailable_error() from None
    return _collection_response(new_prim)


@router.get(
    "/collections/{primitive_id}/installs/{install_id}/update",
)
@handle_db_errors("library.get_collection_update_endpoint")
async def get_collection_update_endpoint(
    primitive_id: uuid.UUID,
    install_id: uuid.UUID,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_LIBRARY_SEARCH),
) -> CollectionUpdateResponse:
    """Surface the update-available state and per-entity delta for an install.

    The delta is grouped per entity type (schemas / agents / checks / pipelines)
    and classifies every manifest pin as added / changed / unchanged / removed,
    with the installed entities each pin maps to and whether each entity was
    operator-modified (preserved on upgrade).
    """
    org_id = _require_organisation_id(principal)
    # FAR-2839: the flag gates authoring, never consumption — a default org
    # must be able to see that a newer published version of its install exists.
    try:
        async with session.begin():
            await _set_rls_context(session, principal)
            # FAR-2883: the update preview is install-scoped; enforce the team
            # boundary before reporting any delta.
            await _resolve_visible_install(
                session,
                principal,
                install_id,
                org_id=org_id,
            )
            report = await detect_collection_update(
                session,
                org_id=org_id,
                install_id=install_id,
                collection_id=primitive_id,
            )
    except UpgradeInstallNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from None
    except ProgrammingError:
        _log.exception("library.get_collection_update_endpoint")
        raise _not_implemented_error() from None
    except SQLAlchemyError:
        _log.exception("library.get_collection_update_endpoint: SQLAlchemyError")
        raise _unavailable_error() from None

    delta: CollectionUpdateDelta | None = None
    if report["delta"] is not None:
        delta = CollectionUpdateDelta(**report["delta"])
    return CollectionUpdateResponse(
        update_available=report["update_available"],
        current_version=report["current_version"],
        available_version=report["available_version"],
        available_version_id=report["available_version_id"],
        delta=delta,
        warnings=report["warnings"],
    )


@router.post(
    "/collections/{primitive_id}/installs/{install_id}/upgrade",
    status_code=status.HTTP_200_OK,
    dependencies=[Depends(audited("library_collection_upgraded", "library_collection", principal_dep=get_current_tenant_user))],
)
@handle_db_errors("library.upgrade_collection_endpoint")
async def upgrade_collection_endpoint(
    primitive_id: uuid.UUID,
    install_id: uuid.UUID,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_LIBRARY_MANAGE),
) -> CollectionUpgradeResponse:
    """Upgrade an installed collection to its newest published version.

    Operator-initiated only (no auto-updates). Unmodified entities whose pin
    changed are reconciled in place; operator-modified entities are preserved
    and reported; added/removed pins and structural pipeline-graph changes are
    reported without action. The install record then points at the new
    version row.
    """
    org_id = _require_organisation_id(principal)
    # FAR-2839: applying a newer published version is consumption, not
    # authoring, so a default org can upgrade a collection it installed.
    try:
        async with session.begin():
            await _set_rls_context(session, principal)
            # FAR-2883: upgrade is install-scoped; enforce the team boundary
            # before the engine reconciles any entity.
            await _resolve_visible_install(
                session,
                principal,
                install_id,
                org_id=org_id,
            )
            report = await upgrade_collection(
                session,
                org_id=org_id,
                created_by=principal.account_id,
                install_id=install_id,
                collection_id=primitive_id,
                secret_use_allowed=_secret_use_allowed(principal),
                secret_use_actor=actor_from_principal(principal),
            )
    except PermissionDenied as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=str(exc),
        ) from None
    except UpgradeInstallNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from None
    except NoUpdateAvailableError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from None
    except CollectionUpgradeError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from None
    except IntegrityError:
        _log.exception("library.upgrade_collection_endpoint")
        raise _conflict_error() from None
    except ProgrammingError:
        _log.exception("library.upgrade_collection_endpoint")
        raise _not_implemented_error() from None
    except SQLAlchemyError:
        _log.exception("library.upgrade_collection_endpoint: SQLAlchemyError")
        raise _unavailable_error() from None

    return CollectionUpgradeResponse(
        install_id=report["install_id"],
        from_version=report["from_version"],
        to_version=report["to_version"],
        reconciled=[CollectionUpgradeReconciledItem(**item) for item in report["reconciled"]],
        preserved=[CollectionUpgradePreservedItem(**item) for item in report["preserved"]],
        reported=[CollectionUpgradeReportedItem(**item) for item in report["reported"]],
        warnings=report["warnings"],
    )
