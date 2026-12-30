"""Library, product-documentation search and integration-status MCP tools.

Extracted VERBATIM from ``farna/api/mcp_server.py`` as a behaviour-preserving
split of that module (structural hardening). Nothing here is reimplemented:
the decorators, signatures, defaults and docstrings are byte-identical.

Registration: importing this module decorates the handlers with
``@mcp.tool`` / ``@mcp.resource`` on the SAME ``MCPServer`` app instance created
in ``farna.api.mcp_server``, so the advertised tool/resource schema is
unchanged. ``mcp_server`` imports this module at the end of its own body,
after ``mcp`` and the shared spine exist, and re-exports the names the rest
of the tree still reaches through it, so ``from farna.api.mcp_server import
<name>`` keeps working.

Shared helpers resolve lazily through ``mcp_tools._patch_surface`` so
``mock.patch("farna.api.mcp_server.<name>")`` still intercepts the call made
from this module (the test suite's stated patch contract).
"""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any, cast

from fastapi import HTTPException
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession

from farna.api.mcp_audit import mcp_audited
from farna.api.mcp_server import (
    _MSG_DB_MIGRATION_REQUIRED,
    _MSG_ERROR_TOKEN_REVOKED,
    _MSG_TOKEN_REVOKED,
    _RETRY_DB,
    _check_node_allowed_tools,
    _ctx_key_grants,
    _ctx_team_id_val,
    _mcp_internal_lifecycle_map_access,
    _require_mcp_internal_lifecycle_map_access,
    _resource_node_scope_error,
    _tool_auth_error,
    _tool_exception_error,
    mcp,
)
from farna.api.mcp_tools._patch_surface import (
    _check_agent_tool_scope,
    _ctx_org_id_val,
    _ctx_role_val,
    _ctx_user_id_val,
    _get_doc_index,
    _log,
    _parse_uuid_param,
    _session,
    get_pipeline,
    get_primitive,
    get_primitive_by_slug,
    library_copy_to_adapt,
    list_primitives,
    validate_current_auth,
)
from farna.api.middleware.sensitive_mask import mask_pipeline_graph_node
from farna.api.routes._connector_team_gate import enforce_connector_team_gate
from farna.api.run_scope import team_boundary_blocked
from farna.api.team_scope import team_membership_exists
from farna.auth.permissions import SECRET_USE_PERMISSION, PermissionDenied, has_effective_permission
from farna.core.environment_profile_pinning import EnvironmentProfileBindingError
from farna.core.library_service import AirGapIntegrationImportError
from farna.core.library_service.grant import (
    GrantError,
    NotRegistrySourcedError,
    grant_collection_agents,
)
from farna.core.library_service.grant import (
    InstallNotFoundError as GrantInstallNotFoundError,
)
from farna.core.library_service.install import (
    CollectionInstallError,
    CollectionNotPublishedError,
    ConnectorBindingUnresolvedError,
    PinResolutionError,
    TriggerInstallOptions,
    _pending_prerequisites,
    install_library_item,
)
from farna.core.library_service.preflight import (
    load_install,
    load_install_entities,
    resolve_bundle_primitive,
)
from farna.core.library_service.preflight import (
    preflight_bundle as _preflight_bundle_primitive,
)
from farna.core.library_service.primitive_types import PRIMITIVE_TYPES
from farna.core.library_service.runnability import Readiness, compute_readiness
from farna.core.mcp.scope_validator import MCPAuthorizationError
from farna.core.secret_use import (
    SecretUseActor,
    SecretUseDenied,
    enforce_library_primitive_secret_use,
    record_library_primitive_stamps,
)
from farna.core.team_visibility import extract_connector_bindings, install_visible_to_viewer
from farna.db.models.team import Team


@mcp.tool(
    description=("Copy a library primitive to the organisation. This creates an editable copy in your organisation; your copy diverges from upstream on first edit."),
)
@mcp_audited("library_primitive_copied", "library_primitive", fail_closed=False)
@_RETRY_DB
async def copy_library_primitive(
    primitive_id: str,
) -> dict[str, Any]:
    if not await validate_current_auth():
        return _tool_auth_error(_MSG_TOKEN_REVOKED)
    try:
        _check_agent_tool_scope("copy_library_primitive")
    except MCPAuthorizationError as exc:
        return {"error": "insufficient_scope", "detail": str(exc)}

    org_id = _ctx_org_id_val()
    pid, pid_err = _parse_uuid_param(primitive_id, "primitive_id")
    if pid_err:
        return pid_err
    assert pid is not None  # nosec B101 -- _parse_uuid_param returns (None, error) only on failure, already handled above

    async with _session(org_id) as s:
        try:
            primitive = await get_primitive(s, org_id, pid)
            if primitive is not None and primitive.primitive_type == "lifecycle_map":
                _require_mcp_internal_lifecycle_map_access()
            if primitive is not None:
                from farna.api.mcp_tools._farna_agents import secret_use_actor_from_mcp

                await enforce_library_primitive_secret_use(
                    s,
                    actor=secret_use_actor_from_mcp(),
                    org_id=org_id,
                    resource_id=None,
                    incoming_content=primitive.content_json,
                    stored_content=None,
                    operation="mcp.copy_library_primitive",
                    copy_or_import=True,
                )
            result = await library_copy_to_adapt(s, org_id, pid, via_mcp=False)
            await record_library_primitive_stamps(
                s,
                org_id=org_id,
                resource_id=result.id,
                content=result.content_json,
            )
        except SecretUseDenied as exc:
            return {"error": "secret_use_required", "detail": exc.detail}
        except LookupError:
            return {"error": "not_found", "primitive_id": primitive_id}
        except AirGapIntegrationImportError as exc:
            # FAR-1784: an air-gap refusal is a policy decision, not a server
            # fault — surface it as a distinct, branchable refusal code with
            # the refusal text instead of the generic server_error arm.
            return {"error": "air_gap_refused", "detail": str(exc)}
        except ProgrammingError:
            _log.exception("copy_library_primitive failed")
            return {"error": "migration_required", "detail": _MSG_DB_MIGRATION_REQUIRED}
        except Exception as exc:
            _log.exception("copy_library_primitive failed")
            return _tool_exception_error("Failed to copy library primitive", exc, "mcp.copy_library_primitive")

    return {
        "status": "copied",
        "primitive_id": str(result.id),
        "name": result.name,
        "slug": result.slug,
    }


@mcp.tool(
    name="search_library",
    description=("Search the library of primitives (schemas, agents, workflows, pipeline templates, test fixtures). Supports filtering by type, text search, and cursor-based pagination. For text output, see the modulo://library resource."),
)
@_RETRY_DB
async def search_library(
    primitive_type: str | None = None,
    search: str | None = None,
    cursor: str | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    try:
        if not await validate_current_auth():
            return _tool_auth_error(_MSG_TOKEN_REVOKED)
        org_id = _ctx_org_id_val()
        try:
            _check_agent_tool_scope("search_library")
            lifecycle_maps_allowed = _mcp_internal_lifecycle_map_access()
        except MCPAuthorizationError as exc:
            return {"error": "insufficient_scope", "detail": str(exc)}
        if not lifecycle_maps_allowed and primitive_type == "lifecycle_map":
            return {"items": [], "total": 0, "next_cursor": None, "has_more": False}
        visible_primitive_types = None
        if not lifecycle_maps_allowed:
            visible_primitive_types = [primitive_name for primitive_name in PRIMITIVE_TYPES if primitive_name != "lifecycle_map"]
        # FAR-2884: ``list_primitives`` gives ``primitive_types`` precedence
        # over the single-value ``primitive_type`` filter. Passing the full
        # visibility list alongside a caller-supplied single type silently
        # ignored that type and returned every visible primitive, so drop the
        # list when a single type is requested. Visibility is still enforced:
        # a lifecycle_map request by a caller without the in-dev grant has
        # already returned empty above, and every other type is visible.
        if primitive_type:
            visible_primitive_types = None
        async with _session(org_id) as s:
            result = await list_primitives(
                s,
                org_id,
                primitive_type=primitive_type,
                primitive_types=visible_primitive_types,
                search=search,
                page=1,
                page_size=limit,
                cursor=cursor,
                # ADR 070 §5: the DB policy on ``library_primitives`` keys on
                # the KEY OWNER's team memberships, not the key's team, so a
                # team-A key must be clamped here explicitly or it lists
                # team-B's team-private primitives.
                team_id=_ctx_team_id_val(),
            )
        return {
            "items": [
                {
                    "id": str(p.id),
                    "name": p.name,
                    "description": p.description,
                    "type": p.primitive_type,
                    "version": p.version,
                    "average_rating": p.average_rating,
                    "tags": list(p.tags) if p.tags else [],
                }
                for p in result.items
            ],
            "total": result.total,
            "next_cursor": result.next_cursor,
            "has_more": result.has_more,
        }
    except ProgrammingError:
        _log.exception("search_library failed")
        return {"error": "migration_required", "detail": _MSG_DB_MIGRATION_REQUIRED}
    except Exception as exc:
        _log.exception("search_library failed")
        return _tool_exception_error("Failed to search library", exc, "mcp.search_library")


# ---------------------------------------------------------------------------
# Context retrieval tools
# ---------------------------------------------------------------------------


@mcp.tool(
    name="search_documentation",
    description=("Search the product surface and navigation for relevant sections. Supports free-text keyword search against routes and pages in the product manifest. Returns Markdown-formatted results."),
)
async def search_documentation(query: str, section: str | None = None) -> dict[str, Any]:
    try:
        if not await validate_current_auth():
            return _tool_auth_error(_MSG_TOKEN_REVOKED)
        # FAR-1976: this tool bypasses the full chokepoint, so it must still
        # enforce the node allowed_tools narrowing leg explicitly.
        _check_node_allowed_tools("search_documentation")
        index = _get_doc_index()
        results = index.search(query, section=section)
        if not results:
            return {"results": "No documentation found for query.", "count": 0}
        formatted = index.format_results(results)
        return {"results": formatted, "count": len(results)}
    except MCPAuthorizationError as exc:
        return {"error": "insufficient_scope", "detail": str(exc)}
    except Exception as exc:
        _log.exception("search_documentation failed")
        return _tool_exception_error("Failed to search documentation", exc, "mcp.search_documentation")


def _integration_status_statements(org_id: Any, key_team_id: Any) -> tuple[Any, Any, Any]:
    """Build the connector/backend/trigger reads for ``get_integration_status``.

    FAR-3176: a team-scoped ``mk_`` key must not learn another team's
    connector/backend names or status, nor count its triggers - DB
    ``rls_team_isolation`` keys on the ACCOUNT's memberships, not the key's
    ``team_id``. Each read therefore takes the explicit key-team clamp the REST
    list routes apply: ``team_scope_clause`` over the row's owner (the trigger
    count derives its owner from the pipeline, like
    ``routes.triggers.list_triggers``, so it joins ``pipelines``). Org-level rows
    (``owner_team_id IS NULL``) stay visible to every team key, so an org-wide key
    takes the unclamped reads.
    """
    from sqlalchemy import func, select

    from farna.db.models.connector_instance import ConnectorInstance
    from farna.db.models.model_backend import ModelBackend
    from farna.db.models.pipeline import Pipeline
    from farna.db.models.trigger import Trigger

    connector_stmt = select(ConnectorInstance).where(ConnectorInstance.organisation_id == org_id)
    backend_stmt = select(ModelBackend).where(ModelBackend.organisation_id == org_id)
    trigger_stmt = select(func.count()).select_from(Trigger).where(Trigger.organisation_id == org_id)
    if key_team_id is not None:
        from farna.db.crud.team_scope import team_scope_clause

        connector_stmt = connector_stmt.where(team_scope_clause(ConnectorInstance.owner_team_id, key_team_id))
        backend_stmt = backend_stmt.where(team_scope_clause(ModelBackend.owner_team_id, key_team_id))
        trigger_stmt = trigger_stmt.join(Pipeline, Trigger.pipeline_id == Pipeline.id).where(team_scope_clause(Pipeline.owner_team_id, key_team_id))
    return connector_stmt, backend_stmt, trigger_stmt


@mcp.tool(
    description=("Get current health status of all connectors, model backends, and triggers. Returns a Markdown table plus structured JSON fields. For individual connector/model-backend details, see modulo://connectors and modulo://model-backends resources."),
)
async def get_integration_status() -> dict[str, Any]:
    try:
        if not await validate_current_auth():
            return _tool_auth_error(_MSG_TOKEN_REVOKED)
        # FAR-1976: this tool bypasses the full chokepoint, so it must still
        # enforce the node allowed_tools narrowing leg explicitly.
        _check_node_allowed_tools("get_integration_status")
        org_id = _ctx_org_id_val()
        key_team_id = _ctx_team_id_val()
        connector_stmt, backend_stmt, trigger_stmt = _integration_status_statements(org_id, key_team_id)

        async with _session(org_id) as s:
            connector_rows = (await s.execute(connector_stmt)).scalars().all()
            backend_rows = (await s.execute(backend_stmt)).scalars().all()
            trigger_count = (await s.execute(trigger_stmt)).scalar_one()

        connector_list: list[dict[str, Any]] = []
        connector_lines = [
            "| Name | Type | Status | Validation Level | Last Check | Error |",
            "|------|------|--------|------------------|------------|-------|",
        ]
        for c in connector_rows:
            last_check = c.last_health_check_at.isoformat() if c.last_health_check_at else "never"
            error = c.last_health_check_error or ""
            vl = getattr(c, "validation_level", None) or "unit-only"
            connector_lines.append(f"| {c.name} | {c.connector_type_id} | {c.status} | {vl} | {last_check} | {error} |")
            connector_list.append(
                {
                    "name": c.name,
                    "type": c.connector_type_id,
                    "status": c.status,
                    "validation_level": vl,
                    "last_check": last_check,
                    "error": error,
                }
            )

        backend_list: list[dict[str, Any]] = []
        backend_lines = [
            "| Name | Provider | Model | Has Credentials | Status | Validation Level |",
            "|------|----------|-------|-----------------|--------|------------------|",
        ]
        for b in backend_rows:
            has_creds = "yes" if b.credentials_ciphertext else "no"
            vl = getattr(b, "validation_level", None) or "unit-only"
            backend_lines.append(f"| {b.name} | {b.provider} | {b.model_id} | {has_creds} | {b.status} | {vl} |")
            backend_list.append(
                {
                    "name": b.name,
                    "provider": b.provider,
                    "model": b.model_id,
                    "has_credentials": bool(b.credentials_ciphertext),
                    "status": b.status,
                    "validation_level": vl,
                }
            )

        parts = [
            f"## Connectors ({len(connector_rows)})",
            "\n".join(connector_lines) if connector_rows else "No connectors configured.",
            "",
            f"## Model Backends ({len(backend_rows)})",
            "\n".join(backend_lines) if backend_rows else "No model backends configured.",
            "",
            f"## Triggers\n\nTotal triggers: {trigger_count}",
        ]
        return {
            "results": "\n".join(parts),
            "connectors": connector_list,
            "model_backends": backend_list,
            "trigger_count": trigger_count,
        }
    except MCPAuthorizationError as exc:
        return {"error": "insufficient_scope", "detail": str(exc)}
    except ProgrammingError:
        _log.exception("get_integration_status failed")
        return {"error": "migration_required", "detail": _MSG_DB_MIGRATION_REQUIRED}
    except Exception as exc:
        _log.exception("get_integration_status failed")
        return _tool_exception_error("Failed to get integration status", exc, "mcp.get_integration_status")


@mcp.resource("modulo://library")
async def resource_library() -> str:
    """List library primitives — schemas, agents, workflows, pipeline templates, test fixtures.

    For filtered browsing, use the ``search_library`` tool instead.
    """
    if not await validate_current_auth():
        return _MSG_ERROR_TOKEN_REVOKED
    # FAR-1976: duplicates the search_library tool — same node-scope gate.
    denied = _resource_node_scope_error("search_library")
    if denied is not None:
        return denied
    try:
        org_id = _ctx_org_id_val()
        lifecycle_maps_allowed = _mcp_internal_lifecycle_map_access()
        visible_primitive_types = None
        if not lifecycle_maps_allowed:
            visible_primitive_types = [primitive_name for primitive_name in PRIMITIVE_TYPES if primitive_name != "lifecycle_map"]
        async with _session(org_id) as s:
            result = await list_primitives(
                s,
                org_id,
                primitive_types=visible_primitive_types,
                page=1,
                page_size=50,
                # Same team boundary as ``search_library``: the resource
                # duplicates the tool's read (FAR-1976 shares its node-scope
                # gate too), so it must share its team clamp.
                team_id=_ctx_team_id_val(),
            )
        if not result.items:
            return "Library is empty."
        lines: list[str] = []
        for p in result.items:
            tags_str = ", ".join(p.tags) if p.tags else ""
            rating_str = f"{p.average_rating:.1f}" if p.average_rating is not None else "N/A"
            desc = f" — {p.description}" if p.description else ""
            lines.append(f"- {p.name} (id={p.id}, type={p.primitive_type}, v{p.version}, tags=[{tags_str}], rating={rating_str}){desc}")
        header = f"Library ({result.total} primitives):"
        return header + "\n" + "\n".join(lines)
    except Exception:
        _log.exception("resource_library failed")
        return "error: Failed to browse library"


def _mask_library_content_for_summary(content: Any, primitive_type: str) -> Any:
    """Mask credential-bearing node fields in a composite primitive's content.

    FAR-1380: a composite primitive's ``content_json`` carries the SAME
    credential-bearing node fields a pipeline graph stores (env_vars /
    context_files / composite_parameter_values / parameter_overrides) — mask
    them with the shipped per-node masker exactly like the pipeline graph
    reads; non-composite content passes through untouched.
    """
    if primitive_type != "composite" or not isinstance(content, dict):
        return content
    nodes = content.get("nodes")
    if not isinstance(nodes, list):
        return content
    masked = dict(content)
    masked["nodes"] = [mask_pipeline_graph_node(node) if isinstance(node, dict) else node for node in nodes]
    return masked


@mcp.resource("modulo://library/{primitive_type}/{slug}")
async def resource_library_detail(primitive_type: str, slug: str) -> str:
    """Get details of a single library primitive by type and slug."""
    if not await validate_current_auth():
        return _MSG_ERROR_TOKEN_REVOKED
    # FAR-1976: the library browse/read surface duplicates search_library —
    # gate under it (there is no separate library-primitive-read tool).
    denied = _resource_node_scope_error("search_library")
    if denied is not None:
        return denied
    try:
        if primitive_type == "lifecycle_map" and not _mcp_internal_lifecycle_map_access():
            return f"Library primitive '{slug}' of type '{primitive_type}' not found."
        org_id = _ctx_org_id_val()
        async with _session(org_id) as s:
            p = await get_primitive_by_slug(s, org_id, primitive_type, slug)

        if p is None:
            return f"Library primitive '{slug}' of type '{primitive_type}' not found."

        # ADR 070 §5: a team-scoped credential must not read another team's
        # team-private primitive. ``get_primitive_by_slug`` filters only
        # ``primitive_type`` + ``slug``, and ``library_primitives`` RLS keys the
        # team policy on the key OWNER's memberships (not the key's own team),
        # so only this explicit boundary holds. Return not-found on mismatch so
        # the response never reveals the foreign row exists — the same
        # indistinguishability the by-id REST read (FAR-2682
        # ``_primitive_visible_to``) and the list resource already apply.
        if team_boundary_blocked(_ctx_team_id_val(), p.owner_team_id):
            return f"Library primitive '{slug}' of type '{primitive_type}' not found."

        tags_str = ", ".join(p.tags) if p.tags else ""
        rating_str = f"{p.average_rating:.2f}" if p.average_rating is not None else "N/A"
        downloads_str = str(p.download_count) if p.download_count is not None else "0"
        desc = p.description or "(no description)"
        content_summary_str = json.dumps(
            _mask_library_content_for_summary(p.content_json, p.primitive_type),
            indent=2,
        )

        parts = [
            f"Name: {p.name}",
            f"ID: {p.id}",
            f"Type: {p.primitive_type}",
            f"Version: {p.version}",
            f"Author: {p.author}",
            f"Tags: [{tags_str}]",
            f"Average Rating: {rating_str}",
            f"Download Count: {downloads_str}",
            f"Description: {desc}",
            f"\nContent Summary:\n{content_summary_str}",
        ]
        return "\n".join(parts)
    except Exception:
        _log.exception("resource_library_detail failed")
        return "error: Failed to get library primitive detail"


# ---------------------------------------------------------------------------
# FAR-2841: library-bundle onboarding over MCP (install / preflight / read /
# grant). Every tool wraps the SAME server-side primitive the UI uses
# (``install_library_item`` / ``install_collection_batch`` /
# ``compute_readiness`` / ``grant_collection_agents``); nothing here is a
# second installer.
# ---------------------------------------------------------------------------


def _readiness_payload(readiness: Readiness) -> dict[str, Any]:
    """Render a ``Readiness`` verdict as a plain MCP payload."""
    return {
        "runnable": readiness.runnable,
        "unmet": [{"code": requirement.code, "detail": requirement.detail} for requirement in readiness.unmet],
    }


async def _append_bundle_audit(
    event_type: str,
    *,
    org_id: uuid.UUID,
    resource_type: str,
    resource_id: uuid.UUID | None,
    payload: dict[str, Any],
) -> None:
    """Append one bundle audit event on a fresh session, best-effort.

    Runs AFTER the tool's own transaction has committed (the same policy as
    ``mcp_audited``), so a failed audit append can neither roll back a
    successful install nor mask the result the caller is about to receive. A
    failure is logged loudly; cancellation always propagates.
    """
    try:
        from farna.core.audit_logger import append_audit_event

        try:
            actor_user_id: uuid.UUID | None = _ctx_user_id_val()
        except Exception:
            actor_user_id = None
        async with _session(org_id) as audit_session:
            await append_audit_event(
                audit_session,
                org_id=org_id,
                event_type=event_type,
                actor_user_id=actor_user_id,
                resource_type=resource_type,
                resource_id=resource_id,
                payload_json=payload,
            )
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.exception(
            "mcp.bundle_audit_append_failed",
            extra={"audit_event_type": event_type, "org_id": str(org_id)},
        )


def _capture_bundle_identity(primitive: Any) -> tuple[uuid.UUID, str, str, str]:
    """Capture a primitive's identity scalars while its session is live."""
    return primitive.id, primitive.slug, primitive.name, primitive.version


async def _resolve_explicit_team(
    session: AsyncSession,
    org_id: uuid.UUID,
    team_id: str | None,
    viewer_team_id: uuid.UUID | None,
    user_id: uuid.UUID,
    role: str | None,
) -> tuple[uuid.UUID | None, dict[str, Any] | None]:
    """Validate an explicit team assignment, or return ``(None, error)``.

    A team-scoped credential may only install into its own team; the team must
    exist in the caller's organisation and be live; and a non-admin caller that
    is not team-scoped may only assign a team they belong to. That last rule is
    the same owner-eligibility gate ``validate_owner_team_for_create`` applies on
    the REST install paths, so MCP cannot assign a resource to a foreign team.
    """
    if team_id is None:
        return None, None
    parsed, parse_error = _parse_uuid_param(team_id, "team_id")
    if parse_error is not None:
        return None, parse_error
    parsed = cast(uuid.UUID, parsed)
    if viewer_team_id is not None and parsed != viewer_team_id:
        return None, {"error": "insufficient_scope", "detail": "A team-scoped credential cannot install a bundle into another team"}
    team = await session.get(Team, parsed)
    if team is None or team.organisation_id != org_id or getattr(team, "deleted_at", None) is not None:
        return None, {"error": "invalid_id", "field": "team_id", "detail": f"Team {parsed} was not found in this organisation"}
    # A team-scoped credential is already confined to its own team above; an org
    # admin may assign any live team; every other caller must hold a membership
    # row in the target team (the non-admin arm of the REST create gate).
    if viewer_team_id is None and (role or "").strip().lower() != "admin":
        is_member = await team_membership_exists(session, account_id=user_id, team_id=parsed)
        if not is_member:
            return None, {"error": "forbidden", "detail": "The caller is not a member of the target team"}
    return parsed, None


async def _resolve_installable_bundle(
    session: AsyncSession,
    org_id: uuid.UUID,
    bundle: str,
    version: str | None,
    viewer_team_id: uuid.UUID | None,
) -> tuple[Any, dict[str, Any] | None]:
    """Resolve a bundle and apply the not-found / version / visibility checks.

    Shared by install and preflight so the two surfaces cannot drift. Returns
    ``(primitive, None)`` on success or ``(None, error_envelope)`` on refusal.
    """
    primitive = await resolve_bundle_primitive(session, org_id, bundle, version)
    if primitive is None:
        return None, {"error": "bundle_not_found", "bundle": bundle, "version": version}
    if version is not None and primitive.version != version:
        return None, {"error": "version_mismatch", "detail": f"Bundle '{primitive.slug}' resolves to version {primitive.version}, not {version}"}
    if not install_visible_to_viewer(primitive.owner_team_id, viewer_team_id):
        return None, {"error": "bundle_not_found", "bundle": bundle, "version": version}
    return primitive, None


async def _run_bundle_install(
    session: AsyncSession,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    primitive: Any,
    explicit_team_id: uuid.UUID | None,
    viewer_team_id: uuid.UUID | None,
    create_triggers: bool,
    trigger_presets: dict[str, dict[str, Any]] | None,
    secret_use_actor: SecretUseActor | None = None,
) -> tuple[Any, dict[str, Any] | None]:
    """Run the install, mapping each domain refusal to its MCP error envelope."""
    try:
        result = await install_library_item(
            session,
            org_id,
            user_id,
            primitive.id,
            owner_team_id=explicit_team_id,
            viewer_team_id=viewer_team_id,
            trigger_options=TriggerInstallOptions(
                create_triggers=create_triggers,
                trigger_presets=trigger_presets,
            ),
            secret_use_allowed=has_effective_permission(
                _ctx_role_val(),
                _ctx_key_grants.get(None),
                SECRET_USE_PERMISSION,
                kill_switch_eligible=False,
            ),
            secret_use_actor=secret_use_actor,
        )
    except CollectionNotPublishedError as exc:
        return None, {"error": "bundle_not_published", "detail": str(exc)}
    except PinResolutionError as exc:
        return None, {"error": "pin_resolution_failed", "detail": str(exc)}
    except ConnectorBindingUnresolvedError as exc:
        return None, {"error": "connector_unresolved", "detail": str(exc)}
    except CollectionInstallError as exc:
        return None, {"error": "install_failed", "detail": str(exc)}
    return result, None


async def _enforce_installed_pipeline_connector_gate(
    session: AsyncSession,
    org_id: uuid.UUID,
    install: Any,
    pipeline_id_value: Any,
) -> None:
    """Apply the REST-parity connector-team gate to a just-materialised graph.

    FAR-1515 parity with the REST install paths: a team-owned install must not
    persist a graph pinning another team's team-private connector. The gate
    raises the named 409 INSIDE this transaction, so the whole install rolls
    back rather than leaving a half-written pipeline behind.
    """
    if not pipeline_id_value:
        return
    installed_pipeline = await get_pipeline(session, uuid.UUID(str(pipeline_id_value)), organisation_id=org_id)
    if installed_pipeline is None:
        return
    await enforce_connector_team_gate(
        session,
        org_id=org_id,
        owner_team_id=install.owner_team_id,
        bindings=extract_connector_bindings(list(installed_pipeline.graph_nodes_json or [])),
    )


async def _run_bundle_install_core(
    *,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    role: str | None,
    viewer_team_id: uuid.UUID | None,
    bundle: str,
    version: str | None,
    idempotency_key: str | None,
    create_triggers: bool,
    trigger_presets: dict[str, dict[str, Any]] | None,
    team_id: str | None,
    secret_use_actor: SecretUseActor | None = None,
) -> dict[str, Any]:
    """Run the install inside its org-scoped transaction, then emit the audit event.

    Kept out of the tool wrapper so the wrapper stays a thin auth/error boundary.
    """
    install_id: uuid.UUID | None = None
    bundle_id: uuid.UUID | None = None
    bundle_slug = ""
    bundle_version = ""
    event_type = "bundle_installed"
    status = "installed"
    response: dict[str, Any] = {}

    async with _session(org_id) as s:
        primitive, bundle_error = await _resolve_installable_bundle(s, org_id, bundle, version, viewer_team_id)
        if bundle_error is not None:
            return bundle_error

        explicit_team_id, team_error = await _resolve_explicit_team(s, org_id, team_id, viewer_team_id, user_id, role)
        if team_error is not None:
            return team_error

        bundle_id, bundle_slug, _bundle_name, bundle_version = _capture_bundle_identity(primitive)

        result, install_error = await _run_bundle_install(
            s,
            org_id,
            user_id,
            primitive,
            explicit_team_id,
            viewer_team_id,
            create_triggers,
            trigger_presets,
            secret_use_actor=secret_use_actor,
        )
        if install_error is not None:
            return install_error

        install = result.install
        install_id = install.install_id
        status = "already_installed" if result.already_installed else "installed"
        event_type = "bundle_already_installed" if result.already_installed else "bundle_installed"
        manifest = dict(install.resolved_manifest or {})
        await _enforce_installed_pipeline_connector_gate(s, org_id, install, manifest.get("pipeline_id"))
        entities = await load_install_entities(s, install.install_id)
        readiness = await compute_readiness(s, install.install_id)
        pending = _pending_prerequisites(install)
        response = {
            "status": status,
            "bundle_id": str(bundle_id),
            "bundle_slug": bundle_slug,
            "bundle_version": bundle_version,
            "install_id": str(install.install_id),
            "collection_id": str(install.collection_id),
            "collection_version": install.collection_version,
            "owner_team_id": str(install.owner_team_id) if install.owner_team_id is not None else None,
            "registry_sourced": install.registry_sourced,
            "agents_granted": install.agents_granted,
            "pipeline_id": manifest.get("pipeline_id"),
            "trigger_ids": list(manifest.get("trigger_ids") or []),
            "installed_entities": entities,
            "readiness": _readiness_payload(readiness),
            "pending_prerequisites": pending,
            "warnings": list(manifest.get("warnings") or []),
            "idempotency_key": idempotency_key,
        }

    # Reaching here means the transaction completed with a successful install
    # (every refusal returned above), so the install id is always present. The
    # audit runs on its own fresh session AFTER the install committed, so an
    # audit failure can never roll back a successful install.
    await _append_bundle_audit(
        event_type,
        org_id=org_id,
        resource_type="library_bundle",
        resource_id=install_id,
        payload={
            "tool": "install_bundle",
            "bundle_id": str(bundle_id) if bundle_id is not None else None,
            "bundle_slug": bundle_slug,
            "bundle_version": bundle_version,
            "status": status,
            "idempotency_key": idempotency_key,
            "pending_connector_count": len(response.get("pending_prerequisites", [])),
        },
    )
    return response


@mcp.tool(
    description=(
        "Install a library bundle (collection, pipeline template or legacy workflow) into "
        "your organisation and materialise its pipeline/agents/schemas. Accepts a bundle id "
        "or slug plus an optional version. Idempotent on (organisation, bundle, version): a "
        "repeat returns status='already_installed' with the same install id, never an error. "
        "Optional create_triggers (default true) and trigger_presets tune the triggers the "
        "bundle declares (non-secret scheduling fields only). Optional team_id assigns the "
        "install (and its materialised entities) to a team."
    ),
)
@_RETRY_DB
async def install_bundle(
    bundle: str,
    version: str | None = None,
    idempotency_key: str | None = None,
    create_triggers: bool = True,
    trigger_presets: dict[str, dict[str, Any]] | None = None,
    team_id: str | None = None,
) -> dict[str, Any]:
    try:
        if not await validate_current_auth():
            return _tool_auth_error(_MSG_TOKEN_REVOKED)
        _check_agent_tool_scope("install_bundle")
        from farna.api.mcp_tools._farna_agents import secret_use_actor_from_mcp

        return await _run_bundle_install_core(
            org_id=_ctx_org_id_val(),
            user_id=_ctx_user_id_val(),
            role=_ctx_role_val(),
            viewer_team_id=_ctx_team_id_val(),
            bundle=bundle,
            version=version,
            idempotency_key=idempotency_key,
            create_triggers=create_triggers,
            trigger_presets=trigger_presets,
            team_id=team_id,
            secret_use_actor=secret_use_actor_from_mcp(),
        )
    except MCPAuthorizationError as exc:
        return {"error": "insufficient_scope", "detail": str(exc)}
    except PermissionDenied as exc:
        return {"error": "insufficient_scope", "detail": str(exc)}
    except EnvironmentProfileBindingError as exc:
        # FAR-3512: caught OUTSIDE the install transaction so the refusal rolls
        # back any flushed CollectionInstall/primitive rows before returning the
        # typed validation envelope (retry then creates a clean install).
        return {"error": "validation_failed", "error_code": exc.error_code, "detail": str(exc)}
    except SecretUseDenied as exc:
        return {"error": "secret_use_required", "detail": exc.detail}
    except HTTPException as exc:
        # The connector-team gate raises the named 409 from inside the install
        # transaction (already rolled back by the time it reaches here).
        return {"error": "connector_team_mismatch", "detail": str(exc.detail)}
    except ProgrammingError:
        _log.exception("install_bundle failed")
        return {"error": "migration_required", "detail": _MSG_DB_MIGRATION_REQUIRED}
    except Exception as exc:
        _log.exception("install_bundle failed")
        return _tool_exception_error("Failed to install library bundle", exc, "mcp.install_bundle")


@mcp.tool(
    description=(
        "Preflight a library bundle before installing it. Reports whether it is published, "
        "its library-collection flag state, the caller's install-permission shortfall, "
        "entity-name slug collisions, team visibility, node-level connector types with no "
        "active local instance, and agent-level connector prerequisites. A model backend is "
        "reported ONLY when the bundle's graph actually uses a model. installable=False means "
        "the install would be refused; the issues list names every blocking reason."
    ),
)
@_RETRY_DB
async def preflight_bundle(
    bundle: str,
    version: str | None = None,
) -> dict[str, Any]:
    try:
        if not await validate_current_auth():
            return _tool_auth_error(_MSG_TOKEN_REVOKED)
        _check_agent_tool_scope("preflight_bundle")

        org_id = _ctx_org_id_val()
        viewer_team_id = _ctx_team_id_val()
        role = _ctx_role_val()
        grants = _ctx_key_grants.get(None)

        async with _session(org_id) as s:
            primitive, bundle_error = await _resolve_installable_bundle(s, org_id, bundle, version, viewer_team_id)
            if bundle_error is not None:
                return bundle_error

            report = await _preflight_bundle_primitive(
                s,
                org_id,
                primitive,
                viewer_team_id=viewer_team_id,
                role=role,
                grants=grants,
                secret_use_allowed=has_effective_permission(
                    role,
                    grants,
                    SECRET_USE_PERMISSION,
                    kill_switch_eligible=False,
                ),
            )
            payload = report.to_dict()

        if not report.installable:
            await _append_bundle_audit(
                "bundle_install_preflight_failed",
                org_id=org_id,
                resource_type="library_bundle",
                resource_id=report.bundle_id,
                payload={
                    "tool": "preflight_bundle",
                    "bundle_id": str(report.bundle_id),
                    "bundle_slug": report.bundle_slug,
                    "bundle_version": report.bundle_version,
                    "issue_codes": [issue.code for issue in report.issues],
                    "permission_shortfall": list(report.permission_shortfall),
                    "unresolvable_connector_types": list(report.unresolvable_connector_types),
                },
            )
        return payload
    except MCPAuthorizationError as exc:
        return {"error": "insufficient_scope", "detail": str(exc)}
    except ProgrammingError:
        _log.exception("preflight_bundle failed")
        return {"error": "migration_required", "detail": _MSG_DB_MIGRATION_REQUIRED}
    except Exception as exc:
        _log.exception("preflight_bundle failed")
        return _tool_exception_error("Failed to preflight library bundle", exc, "mcp.preflight_bundle")


@mcp.tool(
    description=("Read one library-bundle install: its entities, connector checklist, owner team and current runnability verdict (with one entry per unmet requirement). Emits a bundle_readiness_checked audit event."),
)
@_RETRY_DB
async def get_bundle_install(install_id: str) -> dict[str, Any]:
    try:
        if not await validate_current_auth():
            return _tool_auth_error(_MSG_TOKEN_REVOKED)
        _check_agent_tool_scope("get_bundle_install")

        org_id = _ctx_org_id_val()
        viewer_team_id = _ctx_team_id_val()
        parsed_install_id, parse_error = _parse_uuid_param(install_id, "install_id")
        if parse_error is not None:
            return parse_error
        parsed_install_id = cast(uuid.UUID, parsed_install_id)

        audit_payload: dict[str, Any] = {}
        response: dict[str, Any] = {}
        async with _session(org_id) as s:
            install = await load_install(s, org_id, parsed_install_id)
            if install is None or not install_visible_to_viewer(install.owner_team_id, viewer_team_id):
                return {"error": "install_not_found", "install_id": install_id}
            entities = await load_install_entities(s, install.install_id)
            readiness = await compute_readiness(s, install.install_id)
            audit_payload = {
                "tool": "get_bundle_install",
                "install_id": str(parsed_install_id),
                "runnable": readiness.runnable,
                "unmet_codes": [requirement.code for requirement in readiness.unmet],
            }
            response = {
                "install_id": str(install.install_id),
                "collection_id": str(install.collection_id),
                "collection_version": install.collection_version,
                "status": install.status,
                "owner_team_id": str(install.owner_team_id) if install.owner_team_id is not None else None,
                "registry_sourced": install.registry_sourced,
                "agents_granted": install.agents_granted,
                "connector_checklist": [dict(entry) for entry in (install.connector_checklist or []) if isinstance(entry, dict)],
                "pending_prerequisites": _pending_prerequisites(install),
                "installed_entities": entities,
                "readiness": _readiness_payload(readiness),
                "warnings": list((install.resolved_manifest or {}).get("warnings") or []),
                "created_at": install.created_at.isoformat() if install.created_at is not None else None,
            }

        # Reaching here means the install was found (the not-found path returned
        # above), so the audit payload is always populated; emit it
        # unconditionally on its own post-commit session.
        await _append_bundle_audit(
            "bundle_readiness_checked",
            org_id=org_id,
            resource_type="library_bundle",
            resource_id=parsed_install_id,
            payload=audit_payload,
        )
        return response
    except MCPAuthorizationError as exc:
        return {"error": "insufficient_scope", "detail": str(exc)}
    except ProgrammingError:
        _log.exception("get_bundle_install failed")
        return {"error": "migration_required", "detail": _MSG_DB_MIGRATION_REQUIRED}
    except Exception as exc:
        _log.exception("get_bundle_install failed")
        return _tool_exception_error("Failed to read library bundle install", exc, "mcp.get_bundle_install")


@mcp.tool(
    description=("Grant tool/connector access for a registry-sourced library-bundle install's agents (flips agents_granted). Idempotent: granting an already-granted install returns it unchanged. Only applies to registry-sourced installs."),
)
@_RETRY_DB
async def grant_bundle_agents(install_id: str) -> dict[str, Any]:
    try:
        if not await validate_current_auth():
            return _tool_auth_error(_MSG_TOKEN_REVOKED)
        _check_agent_tool_scope("grant_bundle_agents")

        org_id = _ctx_org_id_val()
        viewer_team_id = _ctx_team_id_val()
        parsed_install_id, parse_error = _parse_uuid_param(install_id, "install_id")
        if parse_error is not None:
            return parse_error
        parsed_install_id = cast(uuid.UUID, parsed_install_id)

        readiness: Readiness | None = None
        response: dict[str, Any] = {}
        async with _session(org_id) as s:
            install = await load_install(s, org_id, parsed_install_id)
            if install is None or not install_visible_to_viewer(install.owner_team_id, viewer_team_id):
                return {"error": "install_not_found", "install_id": install_id}
            try:
                granted = await grant_collection_agents(s, org_id, parsed_install_id)
            except GrantInstallNotFoundError:
                return {"error": "install_not_found", "install_id": install_id}
            except NotRegistrySourcedError as exc:
                return {"error": "not_registry_sourced", "detail": str(exc)}
            except GrantError as exc:
                return {"error": "grant_failed", "detail": str(exc)}
            entities = await load_install_entities(s, granted.install_id)
            readiness = await compute_readiness(s, granted.install_id)
            response = {
                "install_id": str(granted.install_id),
                "collection_id": str(granted.collection_id),
                "agents_granted": granted.agents_granted,
                "registry_sourced": granted.registry_sourced,
                "owner_team_id": str(granted.owner_team_id) if granted.owner_team_id is not None else None,
                "installed_entities": entities,
                "readiness": _readiness_payload(readiness),
            }

        await _append_bundle_audit(
            "collection_agents_granted",
            org_id=org_id,
            resource_type="library_collection",
            resource_id=parsed_install_id,
            payload={"tool": "grant_bundle_agents", "install_id": str(parsed_install_id)},
        )
        return response
    except MCPAuthorizationError as exc:
        return {"error": "insufficient_scope", "detail": str(exc)}
    except ProgrammingError:
        _log.exception("grant_bundle_agents failed")
        return {"error": "migration_required", "detail": _MSG_DB_MIGRATION_REQUIRED}
    except Exception as exc:
        _log.exception("grant_bundle_agents failed")
        return _tool_exception_error("Failed to grant library bundle agents", exc, "mcp.grant_bundle_agents")
