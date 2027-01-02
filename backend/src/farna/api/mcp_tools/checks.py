"""Check definitions and check suites MCP tools.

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

import re
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession

from farna.api.mcp_audit import mcp_audited
from farna.api.mcp_server import (
    _CHECK_NAME_MAX_LENGTH,
    _MSG_CHECK_DEF_CREATE_FAILED,
    _MSG_CHECK_DEF_DELETE_FAILED,
    _MSG_CHECK_DEF_UPDATE_FAILED,
    _MSG_DB_MIGRATION_REQUIRED,
    _MSG_TOKEN_REVOKED,
    _MSG_UUID_PARSE_FAILED,
    _RETRY_DB,
    _ctx_key_grants,
    _ctx_team_id_val,
    _parse_optional_uuid,
    _team_scope_error,
    _tool_auth_error,
    _tool_db_shell,
    _tool_exception_error,
    mcp,
)
from farna.api.mcp_tools._patch_surface import (
    _check_agent_tool_scope,
    _ctx_org_id_val,
    _ctx_role_val,
    _ctx_user_id_val,
    _log,
    _parse_uuid_param,
    _session,
    _team_scoped_key_mismatch,
    validate_current_auth,
)
from farna.api.routes.checks import _CHECK_TYPE_PATTERN
from farna.auth.permissions import grants_permit, resolve_required
from farna.auth.team_rbac import ORG_ROLE_HIERARCHY
from farna.core.check_engine.policy_gate import is_policy_gate_raising, is_policy_gate_weakening
from farna.core.mcp.scope_validator import MCPAuthorizationError


@mcp.tool(
    description="List check definitions with cursor-based pagination. Optionally filter by pipeline_id.",
)
@_RETRY_DB
async def list_check_definitions(
    pipeline_id: str | None = None,
    cursor: str | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    try:
        if not await validate_current_auth():
            return _tool_auth_error(_MSG_TOKEN_REVOKED)
        _check_agent_tool_scope("list_check_definitions")

        org_id = _ctx_org_id_val()
        # FAR-1540: malformed filter id -> ``invalid_id``, not ``internal_error``.
        pid, pid_err = _parse_optional_uuid(pipeline_id, "pipeline_id")
        if pid_err is not None:
            return pid_err
        lim = max(1, min(limit, 100))

        from farna.db.crud.pagination import CursorPaginator
        from farna.db.models.check import Check

        async with _session(org_id) as s:
            q = select(Check).where(
                Check.organisation_id == org_id,
                Check.deleted_at.is_(None),
            )
            if pid is not None:
                q = q.where(Check.pipeline_id == pid)

            paginator = CursorPaginator(sort_field="name", sort_dir="asc")
            page = await paginator.paginate(
                s,
                q,
                cursor=cursor,
                limit=lim,
                model=Check,
                compute_total=True,
            )
            rows = page.items

        return {
            "data": [
                {
                    "id": str(d.id),
                    "name": d.name,
                    "type": d.check_type,
                    "pipeline_id": str(d.pipeline_id),
                    "pass_threshold": float(d.pass_threshold) if d.pass_threshold is not None else None,
                    "suite_id": d.suite_id,
                }
                for d in rows
            ],
            "total": page.total,
            "next_cursor": page.next_cursor,
            "has_more": page.has_more,
        }
    except MCPAuthorizationError as exc:
        return {"error": "insufficient_scope", "detail": str(exc)}
    except ProgrammingError:
        _log.exception("list_check_definitions failed")
        return {"error": "migration_required", "detail": _MSG_DB_MIGRATION_REQUIRED}
    except Exception as exc:
        _log.exception("list_check_definitions failed")
        return _tool_exception_error("Failed to list check definitions", exc, "mcp.list_check_definitions")


def _assert_check_type(check_type: str) -> dict[str, Any] | None:
    """Validate an check_type value, returning an error dict or None."""
    if not re.fullmatch(_CHECK_TYPE_PATTERN, check_type):
        return {
            "error": "invalid_check_type",
            "detail": "check_type must be one of: model_judge|regex|json_schema|custom_function|guardrail|human_set",
        }
    return None


def _assert_pass_threshold(pass_threshold: float | None) -> dict[str, Any] | None:
    """Validate a pass_threshold value, returning an error dict or None."""
    if pass_threshold is not None and not (0.0 <= pass_threshold <= 1.0):
        return {
            "error": "invalid_pass_threshold",
            "detail": "pass_threshold must be between 0.0 and 1.0",
        }
    return None


def _assert_gate_write_scope(permission: str) -> None:
    """Apply a PolicyGate permission to the combined MCP check-write path."""
    role = _ctx_role_val()
    if ORG_ROLE_HIERARCHY.get(role or "", -1) < ORG_ROLE_HIERARCHY[resolve_required(permission)]:
        raise MCPAuthorizationError(f"Permission '{permission}' is required for this policy-gate action")
    if not grants_permit(_ctx_key_grants.get(None), permission):
        raise MCPAuthorizationError(f"Permission '{permission}' is not granted to this credential")


def _normalize_gate_reason(reason: str | None) -> str | None:
    """Strip a gate-change reason; a blank reason becomes ``None``."""
    return (reason or "").strip() or None


def _apply_gate_transition(current_action: str, new_action: str, reason: str | None) -> str | None:
    """Apply a change between two distinct, non-null PolicyGate actions.

    Enforcement order is warn < escalate < block FAR-1694 S5: a move to a
    higher rank needs ``gate.enforcement.raise``; a move to a lower rank needs
    ``gate.enforcement.weaken`` and a non-blank audit reason.
    """
    if is_policy_gate_raising(current_action, new_action):
        _assert_gate_write_scope("gate.enforcement.raise")
        return _normalize_gate_reason(reason)
    if is_policy_gate_weakening(current_action, new_action):
        _assert_gate_write_scope("gate.enforcement.weaken")
        normalized = _normalize_gate_reason(reason)
        if not normalized:
            raise MCPAuthorizationError("A non-blank reason is required when weakening a policy gate")
        return normalized
    raise MCPAuthorizationError("Unsupported PolicyGate action transition")


def _assert_gate_transition_scope(current_action: str | None, new_action: str, reason: str | None) -> str | None:
    """Enforce the transition-specific gate permission and normalize its reason."""
    if new_action not in {"warn", "escalate", "block"}:
        raise MCPAuthorizationError("PolicyGate action must be 'warn', 'escalate' or 'block'")
    if current_action is None or current_action == new_action:
        if current_action is None and new_action in {"escalate", "block"}:
            _assert_gate_write_scope("gate.enforcement.raise")
        return _normalize_gate_reason(reason)
    return _apply_gate_transition(current_action, new_action, reason)


def _assert_check_definition_write_scope(action: str, minimum_role: str) -> None:
    """Raise MCPAuthorizationError when the caller is below ``minimum_role``.

    Check-definition create/update is operator-or-admin (FAR-735): the ADR 047
    registry already resolves ``check.definition.create`` / ``check.definition.update``
    to ``operator`` for the MCP tool-scope gate, so the tool-level gate here
    must match or an operator key would pass the scope gate and then be
    rejected in the tool banner. Delete stays admin-only (mirrors the REST
    ``DELETE /checks/{check_id}`` route). A below-floor caller must receive
    ``insufficient_scope`` rather than a silent success.
    """
    if ORG_ROLE_HIERARCHY.get(_ctx_role_val() or "", -1) < ORG_ROLE_HIERARCHY[minimum_role]:
        role_label = "admins" if minimum_role == "admin" else "operators or admins"
        raise MCPAuthorizationError(f"Only {role_label} can {action} check definitions")


def _parse_check_ref_ids(
    primary_value: str,
    primary_field: str,
    node_id: str | None,
) -> tuple[uuid.UUID | None, uuid.UUID | None, dict[str, Any] | None]:
    """Parse a primary check-reference UUID plus an optional node UUID.

    Returns ``(primary, node, None)`` on success or ``(primary_or_None, None,
    error_dict)`` when parsing fails.
    """
    primary, primary_err = _parse_uuid_param(primary_value, primary_field)
    if primary_err is not None:
        return None, None, primary_err
    node: uuid.UUID | None = None
    if node_id is not None:
        node, node_err = _parse_uuid_param(node_id, "node_id")
        if node_err is not None:
            return primary, None, node_err
    return primary, node, None


async def _load_check_def(s: AsyncSession, org_id: uuid.UUID, eid: uuid.UUID) -> Any:
    """Load an org-scoped ``Check`` row; ``None`` when the row does not exist.

    Return type is ``Check | None`` (from ``farna.db.models.check``); written
    as ``Any`` because the import is deferred inside the function body.

    Consolidated single loader (chunk 3b cutover): reads from the ``checks``
    table instead of ``check_definitions``.  Used by the update (W6) and
    delete (W9) impls.
    """
    from farna.db.models.check import Check
    from farna.db.soft_delete import include_soft_deleted

    return (
        await s.execute(
            include_soft_deleted(
                select(Check).where(
                    Check.id == eid,
                    Check.organisation_id == org_id,
                )
            )
        )
    ).scalar_one_or_none()


def _assert_create_check_definition_params(
    name: str,
    check_type: str,
    pass_threshold: float | None,
) -> dict[str, Any] | None:
    """Validate the scalar create-inputs of an check definition; error dict or None."""
    if not name or not name.strip():
        return {"error": "invalid_name", "detail": "name must be a non-empty string"}
    if len(name) > _CHECK_NAME_MAX_LENGTH:
        return {
            "error": "invalid_name",
            "detail": f"name must be at most {_CHECK_NAME_MAX_LENGTH} characters",
        }
    if (err := _assert_check_type(check_type)) is not None:
        return err
    return _assert_pass_threshold(pass_threshold)


async def _create_check_definition_impl(
    pipeline_id: str,
    node_id: str | None,
    name: str,
    check_type: str,
    config_json: dict[str, Any] | None,
    pass_threshold: float | None,
    suite_id: str | None,
    failure_behaviour: str = "warn",
    reason: str | None = None,
) -> dict[str, Any]:
    """Persist a new check definition (an ``Check`` row); shared with the MCP tool wrapper.

    Redirected to write to Check+PolicyGate via the shared helper (FAR-1101 chunk 3b).
    """
    if not await validate_current_auth():
        return _tool_auth_error(_MSG_TOKEN_REVOKED)
    _check_agent_tool_scope("create_check_definition")

    from farna.api.constants import MSG_PIPELINE_NOT_FOUND
    from farna.api.routes.checks import _check_def_to_dict

    if (err := _assert_create_check_definition_params(name, check_type, pass_threshold)) is not None:
        return err

    _assert_check_definition_write_scope("create", "operator")
    if node_id is not None:
        _assert_gate_write_scope("gate.create")
        _assert_gate_transition_scope(None, failure_behaviour, reason)

    org_id = _ctx_org_id_val()
    account_id = _ctx_user_id_val()

    pid, nid, pid_err = _parse_check_ref_ids(pipeline_id, "pipeline_id", node_id)
    if pid_err is not None:
        return pid_err
    assert pid is not None  # nosec B101 -- _parse_uuid_param returns (None, error) only on failure, already handled above

    cfg = config_json if config_json is not None else {}

    from starlette.exceptions import HTTPException as StarletteHTTPException

    from farna.core.check_engine.check_definition_write import create_or_update_check, validate_guardrail_request
    from farna.core.check_engine.policy_gate import PolicyGateBindingViolationError

    # Run guardrail validator; catch HTTPException and convert to MCP error dict
    try:
        validate_guardrail_request(
            check_type=check_type,
            config_json=cfg,
        )
    except StarletteHTTPException as exc:
        return {"error": "validation_failed", "detail": str(exc.detail)}

    from farna.db.models.pipeline import Pipeline

    async with _session(org_id) as s:
        pipeline = (
            await s.execute(
                select(Pipeline).where(
                    Pipeline.id == pid,
                    Pipeline.organisation_id == org_id,
                )
            )
        ).scalar_one_or_none()
        if pipeline is None:
            return {"error": "pipeline_not_found", "detail": MSG_PIPELINE_NOT_FOUND}
        # Team-scoped-key boundary (FAR-3176): a team-scoped credential may only
        # attach an check to a pipeline its own team owns (org-level pipelines stay
        # open). DB ``rls_team_isolation`` keys on the ACCOUNT's memberships, not
        # the key's ``team_id``, so this guard is the only boundary here - the
        # same ``_team_scoped_key_mismatch`` the sibling create/update tools use.
        if _team_scoped_key_mismatch(pipeline.owner_team_id):
            return _team_scope_error("pipeline", pipeline_id)

        try:
            check_row = await create_or_update_check(
                s,
                org_id=org_id,
                account_id=account_id,
                pipeline_id=pid,
                node_id=nid,
                name=name,
                check_type=check_type,
                config_json=cfg,
                failure_behaviour=failure_behaviour,
                pass_threshold=pass_threshold,
                suite_id=suite_id,
            )
        except PolicyGateBindingViolationError as exc:
            return {"error": "validation_failed", "detail": f"PolicyGate binding violation: {exc}"}

        return _check_def_to_dict(check_row)


@mcp.tool(
    description="Create a new check definition (operator or admin). Persists an Check row scoped to the caller's org and returns its details. Requires an operator or admin caller; lower roles receive an insufficient_scope error.",
)
@mcp_audited("check_definition_created", "check_definition", fail_closed=False)
@_RETRY_DB
@_tool_db_shell(
    log_constant=_MSG_CHECK_DEF_CREATE_FAILED,
    integrity_detail="Check definition references a resource that does not exist: {orig}",
    fallback="Failed to create check definition",
    handle_http_exception=True,
)
async def create_check_definition(
    pipeline_id: str,
    node_id: str | None = None,
    name: str = "",
    check_type: str = "",
    config_json: dict[str, Any] | None = None,
    pass_threshold: float | None = None,
    suite_id: str | None = None,
    failure_behaviour: str = "warn",
    reason: str | None = None,
) -> dict[str, Any]:
    return await _create_check_definition_impl(
        pipeline_id,
        node_id,
        name,
        check_type,
        config_json,
        pass_threshold,
        suite_id,
        failure_behaviour,
        reason,
    )


def _assert_update_check_definition_params(
    check_type: str | None,
    pass_threshold: float | None,
    name: str | None,
) -> dict[str, Any] | None:
    """Validate the scalar update-inputs of an check definition; error dict or None."""
    if check_type is not None and (err := _assert_check_type(check_type)) is not None:
        return err
    if (err := _assert_pass_threshold(pass_threshold)) is not None:
        return err
    if name is not None and (not name or not name.strip()):
        return {"error": "invalid_name", "detail": "name must be a non-empty string when provided"}
    if name is not None and len(name) > _CHECK_NAME_MAX_LENGTH:
        return {
            "error": "invalid_name",
            "detail": f"name must be at most {_CHECK_NAME_MAX_LENGTH} characters",
        }
    return None


def _collect_check_definition_updates(
    node_id: str | None,
    nid: uuid.UUID | None,
    name: str | None,
    check_type: str | None,
    config_json: dict[str, Any] | None,
    pass_threshold: float | None,
    suite_id: str | None,
) -> dict[str, Any]:
    """Build the partial-update field map from the provided (non-None) inputs."""
    updates: dict[str, Any] = {}
    if node_id is not None:
        updates["node_id"] = nid
    if name is not None:
        updates["name"] = name
    if check_type is not None:
        updates["check_type"] = check_type
    if config_json is not None:
        updates["config_json"] = config_json
    if pass_threshold is not None:
        updates["pass_threshold"] = pass_threshold
    if suite_id is not None:
        updates["suite_id"] = suite_id
    return updates


async def _load_current_gate(s: AsyncSession, org_id: uuid.UUID, check_id: uuid.UUID) -> Any:
    """Load the live ``PolicyGate`` bound to an check; ``None`` when absent."""
    from farna.db.models.policy_gate import PolicyGate as PolicyGateModel

    gate_result = await s.execute(
        select(PolicyGateModel).where(
            PolicyGateModel.check_id == check_id,
            PolicyGateModel.organisation_id == org_id,
            PolicyGateModel.deleted_at.is_(None),
        )
    )
    return gate_result.scalar_one_or_none()


def _stamp_gate_transition(
    current_gate: Any,
    previous_action: str,
    new_action: str,
    reason: str | None,
) -> None:
    """Record a gate action change on the live gate's pre-version payload."""
    if current_gate is None or reason is None:
        return
    current_gate.pre_version_raw = {
        **(current_gate.pre_version_raw or {}),
        "previous_action": previous_action,
        "new_action": new_action,
        "reason": reason,
    }


def _resolve_gate_update(
    current_gate: Any,
    effective_node_id: uuid.UUID | None,
    failure_behaviour: str | None,
    reason: str | None,
) -> tuple[str, str]:
    """Authorise an check edit's PolicyGate change and pick the values to persist.

    Returns ``(requested_failure_behaviour, current_evaluation_mode)``; a
    requested gate change is recorded on the live gate before it is written.
    """
    if current_gate is not None:
        _assert_gate_write_scope("gate.edit")
    elif effective_node_id is not None and failure_behaviour is not None:
        _assert_gate_write_scope("gate.create")
    current_failure_behaviour = current_gate.action if current_gate is not None else "warn"
    requested_failure_behaviour = failure_behaviour if failure_behaviour is not None else current_failure_behaviour
    if failure_behaviour is not None and effective_node_id is not None:
        transition_reason = _assert_gate_transition_scope(
            current_failure_behaviour if current_gate is not None else None,
            requested_failure_behaviour,
            reason,
        )
        _stamp_gate_transition(current_gate, current_failure_behaviour, requested_failure_behaviour, transition_reason)
    # FAR-939 chunk 12 §3.1: preserve the live gate's evaluation mode
    # across an MCP check edit — mirrors the failure_behaviour
    # preservation above (an check edit must not silently reset a
    # human-mode gate to automatic). The REST update route does the
    # same; the shared helper preserves on None, and passes the live
    # value through here.
    current_evaluation_mode = current_gate.evaluation_mode if current_gate is not None else "automatic"
    return requested_failure_behaviour, current_evaluation_mode


def _validate_check_update_guardrail(check_row: Any, updates: dict[str, Any]) -> dict[str, Any] | None:
    """Validate an check edit's resulting guardrail config; error dict or None."""
    from starlette.exceptions import HTTPException as StarletteHTTPException

    from farna.core.check_engine.check_definition_write import validate_guardrail_request

    # Run guardrail validator; catch HTTPException and convert to MCP error dict
    try:
        validate_guardrail_request(
            check_type=updates.get("check_type", check_row.check_type),
            config_json=updates.get("config_json", check_row.config_json),
        )
    except StarletteHTTPException as exc:
        return {"error": "validation_failed", "detail": str(exc.detail)}
    return None


async def _apply_check_definition_update(
    s: AsyncSession,
    *,
    org_id: uuid.UUID,
    check_row: Any,
    eid: uuid.UUID,
    updates: dict[str, Any],
    failure_behaviour: str,
    current_evaluation_mode: str,
) -> tuple[Any, dict[str, Any] | None]:
    """Persist an check edit through the shared Check+PolicyGate writer.

    Returns ``(row, None)`` on success or ``(None, error_dict)`` when the
    PolicyGate binding refuses the write.
    """
    from farna.core.check_engine.check_definition_write import CheckWriteOptions, create_or_update_check
    from farna.core.check_engine.policy_gate import PolicyGateBindingViolationError

    # Redirect to Check+PolicyGate via the shared helper — version
    # stamping and PolicyGate management are handled internally.
    try:
        row = await create_or_update_check(
            s,
            org_id=org_id,
            account_id=check_row.account_id,
            pipeline_id=check_row.pipeline_id,
            node_id=updates.get("node_id", check_row.node_id),
            name=updates.get("name") or check_row.name or "",
            check_type=updates.get("check_type", check_row.check_type),
            config_json=updates.get("config_json", check_row.config_json),
            failure_behaviour=failure_behaviour,
            pass_threshold=updates.get("pass_threshold", check_row.pass_threshold),
            suite_id=updates.get("suite_id", check_row.suite_id),
            write_options=CheckWriteOptions(
                check_suite_id=updates.get("check_suite_id", getattr(check_row, "check_suite_id", None)),
                existing_check_id=eid,
                evaluation_mode=current_evaluation_mode,
            ),
        )
    except PolicyGateBindingViolationError as exc:
        return None, {"error": "validation_failed", "detail": f"PolicyGate binding violation: {exc}"}
    return row, None


async def _persist_check_definition_update(
    s: AsyncSession,
    *,
    org_id: uuid.UUID,
    eid: uuid.UUID,
    updates: dict[str, Any],
    failure_behaviour: str | None,
    reason: str | None,
) -> tuple[Any, dict[str, Any] | None]:
    """Load, authorise, validate and persist one check-definition edit."""
    from farna.api.routes.checks import _MSG_CHECK_DEFINITION_NOT_FOUND

    if failure_behaviour is not None:
        from farna.db.crud._gate_advisory_lock import acquire_gate_advisory_lock

        await acquire_gate_advisory_lock(eid, s)
    check_row = await _load_check_def(s, org_id, eid)
    if check_row is None:
        return None, {"error": "check_definition_not_found", "detail": _MSG_CHECK_DEFINITION_NOT_FOUND}

    # Resolve current failure_behaviour from the PolicyGate (if any),
    # falling back to "warn" for guardrail-typed / suite-scoped checks.
    current_gate = await _load_current_gate(s, org_id, check_row.id)
    requested_failure_behaviour, current_evaluation_mode = _resolve_gate_update(
        current_gate,
        updates.get("node_id", check_row.node_id),
        failure_behaviour,
        reason,
    )
    guardrail_err = _validate_check_update_guardrail(check_row, updates)
    if guardrail_err is not None:
        return None, guardrail_err
    return await _apply_check_definition_update(
        s,
        org_id=org_id,
        check_row=check_row,
        eid=eid,
        updates=updates,
        failure_behaviour=requested_failure_behaviour,
        current_evaluation_mode=current_evaluation_mode,
    )


async def _update_check_definition_impl(
    check_id: str,
    node_id: str | None,
    name: str | None,
    check_type: str | None,
    config_json: dict[str, Any] | None,
    pass_threshold: float | None,
    suite_id: str | None,
    failure_behaviour: str | None = None,
    reason: str | None = None,
) -> dict[str, Any]:
    """Apply a partial update to an check definition (an ``Check`` row); shared with the MCP tool wrapper.

    Redirected to write to Check+PolicyGate via the shared helper (FAR-1101 chunk 3b).
    """
    if not await validate_current_auth():
        return _tool_auth_error(_MSG_TOKEN_REVOKED)
    _check_agent_tool_scope("update_check_definition")

    from farna.api.routes.checks import _check_def_to_dict

    val_err: dict[str, Any] | None = _assert_update_check_definition_params(check_type, pass_threshold, name)
    if val_err is not None:
        return val_err

    _assert_check_definition_write_scope("update", "operator")

    org_id = _ctx_org_id_val()

    eid, nid, params_err = _parse_check_ref_ids(check_id, "check_id", node_id)
    if params_err is not None:
        return params_err
    assert eid is not None  # nosec B101 -- _parse_uuid_param returns (None, error) only on failure, already handled above

    updates = _collect_check_definition_updates(
        node_id=node_id,
        nid=nid,
        name=name,
        check_type=check_type,
        config_json=config_json,
        pass_threshold=pass_threshold,
        suite_id=suite_id,
    )

    async with _session(org_id) as s:
        check_row, write_err = await _persist_check_definition_update(
            s,
            org_id=org_id,
            eid=eid,
            updates=updates,
            failure_behaviour=failure_behaviour,
            reason=reason,
        )
        if write_err is not None:
            return write_err
        return _check_def_to_dict(check_row)


@mcp.tool(
    description="Update an check definition (operator or admin). Bumps the "
    "definition version and snapshots the pre-edit config, mirroring the REST "
    "semantics. Requires an operator or admin caller; lower roles receive an "
    "insufficient_scope error. "
    "NOTE: because None means 'not provided' in the tool signature, nullable "
    "fields (node_id, pass_threshold, suite_id) cannot be cleared to NULL via "
    "this tool - the REST PUT route must be used to unset them.",
)
@mcp_audited("check_definition_updated", "check_definition", fail_closed=False)
@_RETRY_DB
@_tool_db_shell(
    log_constant=_MSG_CHECK_DEF_UPDATE_FAILED,
    integrity_detail="Update would violate a constraint. Check referenced pipeline/suite: {orig}",
    fallback="Failed to update check definition",
    handle_http_exception=True,
)
async def update_check_definition(
    check_id: str,
    node_id: str | None = None,
    name: str | None = None,
    check_type: str | None = None,
    config_json: dict[str, Any] | None = None,
    pass_threshold: float | None = None,
    suite_id: str | None = None,
    failure_behaviour: str | None = None,
    reason: str | None = None,
) -> dict[str, Any]:
    return await _update_check_definition_impl(
        check_id,
        node_id,
        name,
        check_type,
        config_json,
        pass_threshold,
        suite_id,
        failure_behaviour,
        reason,
    )


async def _audit_check_def_delete(
    s: AsyncSession,
    org_id: uuid.UUID,
    account_id: uuid.UUID,
    eid: uuid.UUID,
    hard: bool,
    soft: bool,
    check_name: str,
) -> None:
    """Best-effort audit event for a guardrail check-definition delete."""
    from farna.core.audit_logger import append_audit_event

    try:
        await append_audit_event(
            s,
            org_id=org_id,
            event_type="check_definition.soft_deleted" if soft else "check_definition.purged",
            actor_user_id=account_id,
            resource_type="check_definition",
            resource_id=eid,
            payload_json={"check_id": str(eid), "name": check_name, "purge": hard},
        )
    except Exception:
        _log.exception(
            "delete_check_definition_audit_failed",
            extra={"org_id": str(org_id), "check_id": str(eid)},
        )


async def _delete_check_definition_impl(check_id: str, hard: bool) -> dict[str, Any]:
    """Soft-delete or purge an Check; shared with the MCP tool wrapper.

    Reads from the ``checks`` table (chunk 3b cutover). Soft-delete stamps
    ``deleted_at``/``deleted_by`` on the ``Check`` and its live ``PolicyGate``
    (if any) in the same transaction. Hard-delete removes the ``Check`` row
    (``PolicyGate`` cascades via ``ON DELETE CASCADE``); ``PolicyGateDecision``
    rows block hard-delete via RESTRICT — both keys checked (``check_id``
    direct and ``policy_gate_id`` cascade).
    """
    if not await validate_current_auth():
        return _tool_auth_error(_MSG_TOKEN_REVOKED)
    _check_agent_tool_scope("delete_check_definition")

    from farna.api.routes.checks import _MSG_CHECK_DEFINITION_NOT_FOUND

    _assert_check_definition_write_scope("delete", "admin")

    org_id = _ctx_org_id_val()
    account_id = _ctx_user_id_val()

    eid, eid_err = _parse_uuid_param(check_id, "check_id")
    if eid_err is not None:
        return eid_err
    assert eid is not None  # nosec B101 -- _parse_uuid_param returns (None, error) only on failure, already handled above

    async with _session(org_id) as s:
        check_row = await _load_check_def(s, org_id, eid)
        if check_row is None:
            return {"error": "check_definition_not_found", "detail": _MSG_CHECK_DEFINITION_NOT_FOUND}

        is_guardrail = check_row.check_type == "guardrail"
        soft = is_guardrail and not hard
        check_name = check_row.name
        if soft:
            now = datetime.now(UTC)
            check_row.deleted_at = now
            check_row.deleted_by = account_id
            # Soft-delete the live PolicyGate (if any) in the same
            # transaction — no orphaned gate enforcing silently.
            from farna.db.models.policy_gate import PolicyGate

            gate_result = await s.execute(
                select(PolicyGate).where(
                    PolicyGate.check_id == check_row.id,
                    PolicyGate.organisation_id == org_id,
                    PolicyGate.deleted_at.is_(None),
                )
            )
            gate = gate_result.scalar_one_or_none()
            if gate is not None:
                gate.deleted_at = now
                gate.deleted_by = account_id
        else:
            # Hard-delete: PolicyGate cascades via ON DELETE CASCADE;
            # PolicyGateDecision rows block via RESTRICT (both keys:
            # check_id direct + policy_gate_id cascade).
            try:
                await s.delete(check_row)
                await s.flush()
            except IntegrityError:
                return {
                    "error": "delete_blocked_by_decisions",
                    "detail": ("Cannot hard-delete check: existing decision rows prevent removal (RESTRICT on check_id and/or policy_gate_id)"),
                }
        if is_guardrail:
            await _audit_check_def_delete(s, org_id, account_id, eid, hard, soft, check_name or "")
    return {"id": str(eid), "soft_deleted": soft, "hard_deleted": not soft}


@mcp.tool(
    description="Delete an check definition (admin only). Guardrail check definitions are SOFT-deleted (deleted_at stamped) by default; a second, admin-only hard purge (hard=True) removes the row outright. Non-admins receive an insufficient_scope error.",
)
@mcp_audited("check_definition_deleted", "check_definition", fail_closed=True)
@_RETRY_DB
@_tool_db_shell(
    log_constant=_MSG_CHECK_DEF_DELETE_FAILED,
    integrity_detail="Delete would violate a constraint: {orig}",
    fallback="Failed to delete check definition",
)
async def delete_check_definition(
    check_id: str,
    hard: bool = False,
) -> dict[str, Any]:
    return await _delete_check_definition_impl(check_id, hard)


@mcp.tool(
    name="list_check_suites",
    description=("List check suites in the organisation with page-based pagination (mirrors GET /api/v1/checks/check-suites)."),
)
@_RETRY_DB
async def list_check_suites(page: int = 1, page_size: int = 20, workspace_id: str | None = None) -> dict[str, Any]:
    try:
        if not await validate_current_auth():
            return _tool_auth_error(_MSG_TOKEN_REVOKED)
        _check_agent_tool_scope("list_check_suites")
        parsed_workspace_id, workspace_err = _parse_optional_uuid(workspace_id, "workspace_id")
        if workspace_err is not None:
            return workspace_err

        from sqlalchemy import func as sa_func

        from farna.db.crud.workspace import require_workspace_open
        from farna.db.models.check_suite import CheckSuite

        org_id = _ctx_org_id_val()
        key_team_id = _ctx_team_id_val()
        pg = max(1, page)
        ps = max(1, min(page_size, 100))

        # Team-scoped-key boundary (FAR-3176): mirror ``get_check_suite``'s gate as
        # a list clamp. DB ``rls_team_isolation`` keys on the ACCOUNT's
        # memberships, not the key's ``team_id``, so a team-scoped key whose
        # account is also in another team would otherwise see that team's
        # suites. Org-level suites (``owner_team_id IS NULL``) stay visible to
        # every team key; the count and the page apply the SAME clamp so
        # ``total`` cannot drift from the rows.
        team_filter: list[Any] = []
        if key_team_id is not None:
            from farna.db.crud.team_scope import team_scope_clause

            team_filter.append(team_scope_clause(CheckSuite.owner_team_id, key_team_id))
        if parsed_workspace_id is not None:
            team_filter.append(CheckSuite.workspace_id == parsed_workspace_id)

        async with _session(org_id) as s:
            if parsed_workspace_id is not None:
                await require_workspace_open(
                    s,
                    workspace_id=parsed_workspace_id,
                    org_id=org_id,
                    account_id=_ctx_user_id_val(),
                    org_role=_ctx_role_val(),
                )
            total = (await s.execute(select(sa_func.count(CheckSuite.id)).where(CheckSuite.organisation_id == org_id, *team_filter))).scalar() or 0
            q = select(CheckSuite).where(CheckSuite.organisation_id == org_id, *team_filter).order_by(CheckSuite.created_at.desc()).offset((pg - 1) * ps).limit(ps)
            rows = list((await s.execute(q)).scalars().all())

        return {
            "data": [_check_suite_item(suite) for suite in rows],
            "total": total,
            "page": pg,
            "page_size": ps,
        }
    except MCPAuthorizationError as exc:
        return {"error": "insufficient_scope", "detail": str(exc)}
    except ProgrammingError:
        _log.exception("list_check_suites failed")
        return {"error": "migration_required", "detail": _MSG_DB_MIGRATION_REQUIRED}
    except Exception as exc:
        _log.exception("list_check_suites failed")
        return _tool_exception_error("Failed to list check suites", exc, "mcp.list_check_suites")


@mcp.tool(
    name="get_check_suite",
    description=("Get a single check suite by ID (mirrors GET /api/v1/checks/check-suites/{suite_id})."),
)
@_RETRY_DB
async def get_check_suite(suite_id: str) -> dict[str, Any]:
    try:
        if not await validate_current_auth():
            return _tool_auth_error(_MSG_TOKEN_REVOKED)
        _check_agent_tool_scope("get_check_suite")

        from farna.db.models.check_suite import CheckSuite

        org_id = _ctx_org_id_val()
        sid, sid_err = _parse_uuid_param(suite_id, "suite_id")
        if sid_err:
            return sid_err
        if sid is None:
            return {"error": "invalid_id", "field": "suite_id", "detail": _MSG_UUID_PARSE_FAILED}

        async with _session(org_id) as s:
            result = await s.execute(
                select(CheckSuite).where(
                    CheckSuite.id == sid,
                    CheckSuite.organisation_id == org_id,
                )
            )
            suite = result.scalar_one_or_none()

        if suite is None:
            return {"error": "not_found", "detail": f"Check suite {suite_id} not found"}
        # Team-scoped-key boundary (same pattern as get_pipeline_graph).
        if _team_scoped_key_mismatch(suite.owner_team_id):
            return _team_scope_error("check_suite", suite_id)

        return _check_suite_item(suite)
    except MCPAuthorizationError as exc:
        return {"error": "insufficient_scope", "detail": str(exc)}
    except ProgrammingError:
        _log.exception("get_check_suite failed")
        return {"error": "migration_required", "detail": _MSG_DB_MIGRATION_REQUIRED}
    except Exception as exc:
        _log.exception("get_check_suite failed")
        return _tool_exception_error("Failed to get check suite", exc, "mcp.get_check_suite")


def _check_suite_item(suite: Any) -> dict[str, Any]:
    """Serialize one ``CheckSuite`` row (mirrors the REST CheckSuiteResponse)."""
    return {
        "id": str(suite.id),
        "name": suite.name,
        "description": suite.description,
        "version": suite.version,
        "owner_team_id": str(suite.owner_team_id) if suite.owner_team_id else None,
        "visibility": suite.visibility,
        "workspace_id": str(suite.workspace_id) if suite.workspace_id else None,
        "check_definition_ids": [str(eid) for eid in (suite.check_definition_ids or [])],
        "created_at": suite.created_at.isoformat() if suite.created_at else None,
        "updated_at": suite.updated_at.isoformat() if suite.updated_at else None,
    }
