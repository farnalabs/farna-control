"""Sensitive data masking utilities and reveal endpoint.

Provides DOM-safe masking for credentials, API keys, and secrets returned in
API responses. A server-authenticated reveal endpoint allows temporary
30-second unmasking via Redis-backed tokens.
"""

import json
import logging
import uuid
from collections.abc import Iterator
from typing import Annotated, Any, cast

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, PlainSerializer
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession

from farna.api.dependencies import get_db_session, require_system_or_org_admin
from farna.auth.jwt import TenantPrincipal
from farna.auth.permissions import SENSITIVE_REVEAL_PERMISSION
from farna.auth.secret_storage import SecretStorageError, decode_stored_secret_scoped
from farna.core.audit_logger import append_audit_event_isolated
from farna.core.graph_validator.mask_sentinel import (
    GRAPH_NODE_SECRET_FIELDS,
    MASK_SENTINEL_ISSUE_CODE,
    find_mask_sentinel_values,
    find_unresolved_mask_sentinels,
    format_mask_sentinel_detail,
    format_mask_sentinel_path,
)
from farna.core.secret_patterns import (
    SENSITIVE_VALUE_MASK,
    is_corrupted_mask_echo,
    is_sensitive_env_key,
    is_sensitive_key,
    mask_binding_snapshot_payload,
    mask_config_json,
    mask_secret_values_in_text,
)
from farna.db.crud.team_scope import team_scope_clause
from farna.db.models.sso_provider import SsoProvider
from farna.db.rls import set_rls_org, set_rls_user_context
from farna.settings import Settings, get_settings

# Re-exported so API-layer callers can import from the documented location.
# Required because mypy runs under `strict` (no_implicit_reexport = True).
__all__ = [
    "CORRUPTED_MASK_ISSUE_CODE",
    "SENSITIVE_VALUE_MASK",
    "is_sensitive_env_key",
    "is_sensitive_key",
    "mask_binding_snapshot_payload",
    "mask_config_json",
    "mask_pipeline_graph_node",
    "merge_masked_config",
    "merge_masked_config_json",
    "merge_masked_graph_nodes",
    "resolve_and_reject_mask_sentinels",
]

_log = logging.getLogger(__name__)

#: Error code for the FAR-3206 corrupted-mask rejection. A value on a
#: credential-bearing graph node field that looks like the read-side mask but is
#: not the exact canonical sentinel (truncated, a wrong codepoint, U+FFFD, or a
#: mojibake decode) is REFUSED rather than persisted as a new credential — the
#: same family as :data:`MASK_SENTINEL_ISSUE_CODE` but for the corrupted class
#: the exact-substring sentinel detector cannot see.
CORRUPTED_MASK_ISSUE_CODE = "CORRUPTED_CREDENTIAL_MASK"

# The DOM-side mask constant, the canonical secret-format redaction patterns,
# the value-pattern list, the sensitive-KEY classifier
# (``_SENSITIVE_KEY_PATTERNS`` / ``is_sensitive_key`` / ``is_sensitive_env_key``)
# and the shared raw patterns (``SECRET_VALUE_PATTERNS``,
# ``mask_secret_values_in_text``, ``GITHUB_PAT_PATTERN``, ``AWS_ACCESS_KEY_PATTERN``)
# are all defined ONCE in :mod:`farna.credential_redaction` (the canonical single
# source of truth) so the redaction sites can never drift. It is a dependency-
# free leaf (no other ``farna`` imports), so core redaction and export paths,
# the DB/capture write boundaries and the API layer can all share the same
# definitions without violating the ``core-does-not-import-api`` contract.
# :mod:`farna.core.secret_patterns` re-exports the historical names for core and
# API callers (and owns the corrupted-mask detector and trigger-config key
# vocabulary); this module re-exports the names its callers import from here.


def mask_sensitive_value(value: str) -> str:
    return SENSITIVE_VALUE_MASK if value else value


def _is_masked_echo(value: Any) -> bool:
    return isinstance(value, str) and SENSITIVE_VALUE_MASK in value


def _contains_masked_echo(value: Any) -> bool:
    """Recursively detect any masked-echo string anywhere in *value*.

    Unlike :func:`_is_masked_echo` (top-level string only), this walks dict
    and list containers so a list-of-dicts whose elements carry a masked secret
    (e.g. a round-tripped ``operations`` entry) is correctly recognised as a
    partial GET->PATCH payload rather than a fully-specified value.
    """
    if isinstance(value, str):
        return _is_masked_echo(value)
    if isinstance(value, dict):
        return any(_contains_masked_echo(v) for v in value.values())
    if isinstance(value, list):
        return any(_contains_masked_echo(v) for v in value)
    return False


def merge_masked_config_json(current: dict[str, Any], incoming: dict[str, Any]) -> dict[str, Any]:
    """Deep-merge *incoming* into *current*, refusing to persist the DOM mask.

    A PATCH read-modify-write round-trip sends back the masked value it was
    handed by a prior GET. Persisting that mask literal would clobber the real
    stored secret, so any incoming string containing
    :data:`SENSITIVE_VALUE_MASK` is skipped at every nesting depth (the existing
    value is preserved). ``None`` values delete the key; nested dicts are merged
    recursively rather than replaced wholesale. A list value that contains NO
    masked echo is treated as the caller's complete intended value and replaces
    the stored list wholesale (so non-secret scalar lists such as the
    ``allowed_hosts`` SSRF egress allowlist can be shrunk or cleared); a list
    that DOES contain a masked echo is merged positionally so stored secrets
    are never clobbered.
    """
    return cast(dict[str, Any], _deep_merge(current, incoming))


def _deep_merge(current: Any, incoming: Any) -> Any:
    if isinstance(current, dict) and isinstance(incoming, dict):
        merged: dict[str, Any] = dict(current)
        for k, v in incoming.items():
            if _is_masked_echo(v):
                continue
            if isinstance(v, dict):
                merged[k] = _deep_merge(merged.get(k, {}), v)
            elif isinstance(v, list):
                merged[k] = _merge_list(merged.get(k), v)
            elif v is None:
                merged.pop(k, None)
            else:
                merged[k] = v
        return merged
    if isinstance(current, list) and isinstance(incoming, list):
        return _merge_list(current, incoming)
    return incoming


def _merge_list_item(merged_list: list[Any], idx: int, item: Any) -> None:
    """Merge ONE incoming element into ``merged_list`` at ``idx`` in place.

    A dict / list element at a position already holding the same kind is merged
    recursively; otherwise it is appended. A masked echo is skipped (stored
    value preserved); any other element replaces the stored one at its index,
    or is appended when the incoming list is longer.
    """
    existing = merged_list[idx] if idx < len(merged_list) else None
    if isinstance(item, dict) and isinstance(existing, dict):
        merged_list[idx] = _deep_merge(existing, item)
    elif isinstance(item, list) and isinstance(existing, list):
        merged_list[idx] = _merge_list(existing, item)
    elif isinstance(item, (dict, list)):
        merged_list.append(item)
    elif _is_masked_echo(item):
        return
    elif idx < len(merged_list):
        merged_list[idx] = item
    else:
        merged_list.append(item)


def _merge_list(current: Any, incoming: list[Any]) -> list[Any]:
    """Merge an incoming list into a stored list, skipping masked echoes.

    A PATCH read-modify-write round-trip sends back the masked list it was
    handed by a prior GET. Persisting those mask literals would clobber the
    real stored secrets, so every element that is a masked echo is skipped at
    its index (the stored value is preserved). Elements carrying a real change
    replace the stored element; new elements are appended; nested dicts / lists
    are merged recursively rather than replaced wholesale. An incoming list
    that is entirely masked echoes therefore leaves the stored list intact.
    """
    if not isinstance(incoming, list):
        return incoming
    # A fully-specified (non-secret) list is a WHOLE-LIST REPLACEMENT, not a
    # positional merge. The GET->PATCH round-trip only re-emits masked echoes
    # for list elements that actually contain secrets; any list that carries NO
    # masked echo is the caller's complete intended value, so honour shrink and
    # removal (e.g. narrowing the ``allowed_hosts`` SSRF/egress allowlist) rather
    # than silently preserving stale tail elements. Only a list that DOES
    # contain a masked echo falls through to the position-preserving merge, so a
    # stored secret can never be clobbered by a round-tripped mask literal.
    if not _contains_masked_echo(incoming):
        return list(incoming)
    merged_list: list[Any] = list(current) if isinstance(current, list) else []
    for idx, item in enumerate(incoming):
        _merge_list_item(merged_list, idx, item)
    return merged_list


def merge_masked_config(current: dict[str, Any] | None, update: dict[str, Any]) -> dict[str, Any]:
    """MERGE *update* into *current* without clobbering masked secrets.

    A masked placeholder (``SENSITIVE_VALUE_MASK``) never overwrites the stored
    secret (read-modify-write round-trip guard); an explicit ``None`` clears the
    key; a missing key is left intact. The merge is shallow. This is the single
    shared implementation previously duplicated in ``triggers.py``,
    ``connectors.py``, ``error_forwarder_config.py`` and ``mcp_server.py``.
    """
    merged = dict(current or {})
    for k, v in update.items():
        if isinstance(v, str) and v == SENSITIVE_VALUE_MASK:
            continue
        if v is None:
            merged.pop(k, None)
        else:
            merged[k] = v
    return merged


SensitiveValue = Annotated[
    str,
    PlainSerializer(
        lambda v: SENSITIVE_VALUE_MASK if v else v,
        return_type=str,
        when_used="always",
    ),
]


router = APIRouter(prefix="/api/v1/admin/sensitive", tags=["sensitive"])


class RevealRequest(BaseModel):
    resource_type: str
    resource_id: str
    field: str | None = None


class RevealResponse(BaseModel):
    token: str
    value: str
    expires_in_seconds: int = 30


async def _fetch_connector_value(
    session: AsyncSession,
    principal: TenantPrincipal,
    resource_uuid: uuid.UUID,
    field: str | None,
) -> str:
    """Reveal a connector's config field (or whole config) for its own org.

    Applies the ADR 070 §5 team boundary — ``team_scope_clause`` over
    ``owner_team_id``, the same predicate the connector list/get CRUD paths use
    (``db.crud.connector_instance._connector_instance_filters``) — whenever the
    caller's credential carries a team (``principal.team_id``). A team-scoped
    credential can then reveal only org-level connectors and its own team's,
    exactly as it can list them.

    Today this route is guarded by ``require_system_or_org_admin``, which
    resolves through the JWT-only ``get_current_tenant_user``; only the ``mk_``
    API-key path (``_resolve_api_key_principal``) ever stamps ``team_id``, so
    ``principal.team_id`` is ``None`` for every principal that can reach this
    handler. The guard is therefore defence in depth: it keeps the reveal from
    becoming a boundary bypass if the route's credential gate is ever widened to
    any-credential, matching the MCP surface's ``_team_scoped_key_mismatch``.
    """
    from farna.db.models.connector_instance import ConnectorInstance

    clauses = [
        ConnectorInstance.id == resource_uuid,
        ConnectorInstance.organisation_id == principal.organisation_id,
    ]
    if principal.team_id is not None:
        clauses.append(team_scope_clause(ConnectorInstance.owner_team_id, principal.team_id))
    connector_result = await session.execute(select(ConnectorInstance).where(*clauses))
    ci = connector_result.scalar_one_or_none()
    if ci is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Connector not found")
    raw = ci.config_json.get(field, "") if field else json.dumps(ci.config_json)
    return raw if isinstance(raw, str) else json.dumps(raw)


async def _fetch_sso_provider_value(
    session: AsyncSession,
    principal: TenantPrincipal,
    resource_uuid: uuid.UUID,
    settings: Settings,
) -> str:
    """Decrypt and reveal an SSO provider's stored client secret for its org."""
    provider_result = await session.execute(
        select(SsoProvider).where(
            SsoProvider.id == resource_uuid,
            SsoProvider.organisation_id == principal.organisation_id,
        )
    )
    provider = provider_result.scalar_one_or_none()
    if provider is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="SSO provider not found")
    if provider.client_secret is None:
        return ""
    try:
        return await decode_stored_secret_scoped(session, provider.client_secret, settings.fernet_key, org_id=principal.organisation_id)
    except SecretStorageError:
        _log.exception("middleware.sensitive_mask.invalid_sso_secret")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Stored SSO provider secret is invalid",
        ) from None


async def _fetch_observability_value(
    session: AsyncSession,
    principal: TenantPrincipal,
    field: str | None,
) -> str:
    """Reveal the current org's observability (OTel) config field or whole config."""
    from farna.db.models.organisation import Organisation

    config_result = await session.execute(select(Organisation.otel_config_json).where(Organisation.id == principal.organisation_id))
    row = config_result.scalar_one_or_none()
    config: dict[str, Any] = row or {}
    if field:
        value = config.get(field, "")
        return value if isinstance(value, str) else json.dumps(value)
    return json.dumps(config)


async def _fetch_value(
    payload: RevealRequest,
    session: AsyncSession,
    principal: TenantPrincipal,
    settings: Settings,
) -> str:
    resource_id = payload.resource_id
    field = payload.field

    try:
        resource_uuid = uuid.UUID(resource_id)
    except ValueError as exc:
        # The path body field is an untyped str (RevealRequest.resource_id);
        # parse it up front so a malformed id is a clean 400 instead of an
        # uncaught ValueError bubbling out of every resource branch as a 500.
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="resource_id must be a valid UUID",
        ) from exc

    if payload.resource_type == "connector":
        return await _fetch_connector_value(session, principal, resource_uuid, field)
    if payload.resource_type == "sso_provider":
        return await _fetch_sso_provider_value(session, principal, resource_uuid, settings)
    if payload.resource_type == "observability":
        return await _fetch_observability_value(session, principal, field)

    raise HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail=f"Unknown resource_type: {payload.resource_type}",
    )


async def _emit_reveal_audit(
    session: AsyncSession,
    principal: TenantPrincipal,
    payload: RevealRequest,
    *,
    outcome: str,
) -> None:
    """Record a reveal attempt in the audit chain.

    Every other privileged reveal/decrypt path in the repo leaves a trace; this
    one previously left none. The event carries the resource type/id and the
    field requested so the access is attributable — and deliberately NEVER the
    revealed value or the reveal token. ``audited()`` records handler errors as
    denials, so the explicit handler equivalent does the same for this route.

    Written on a fresh post-commit transaction (``append_audit_event_isolated``)
    so a broken audit append is logged and swallowed rather than changing the
    response, and so it cannot disturb the route's own read transaction.
    """
    try:
        resource_uuid: uuid.UUID | None = uuid.UUID(payload.resource_id)
    except ValueError:
        resource_uuid = None
    await append_audit_event_isolated(
        session,
        principal,
        resource_type=payload.resource_type,
        resource_id=resource_uuid,
        event_type="sensitive_value_revealed",
        payload={
            "resource_type": payload.resource_type,
            "resource_id": payload.resource_id,
            "field": payload.field,
            "outcome": outcome,
        },
        log_key="middleware.sensitive_mask.sensitive_value_revealed.append_failed",
    )


@router.post("/reveal")
async def reveal_sensitive_value(
    payload: RevealRequest,
    settings: Annotated[Settings, Depends(get_settings)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    principal: TenantPrincipal = require_system_or_org_admin(SENSITIVE_REVEAL_PERMISSION),
) -> RevealResponse:

    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            await set_rls_user_context(session, principal.account_id, principal.org_role)
            actual_value = await _fetch_value(payload, session, principal, settings)
    except HTTPException:
        # Mirrors the audited() convention: a refused reveal is recorded as an
        # errored attempt (the plan gate and invalid-UUID 400 run before the
        # handler, so they are not reachable here). The response is unchanged.
        await _emit_reveal_audit(session, principal, payload, outcome="error")
        raise
    except ProgrammingError:
        _log.exception("middleware.sensitive_mask")

        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail="This feature is not available. Run database migrations to enable it.",
        ) from None

    await _emit_reveal_audit(session, principal, payload, outcome="success")

    try:
        redis = Redis.from_url(settings.redis_url, decode_responses=True)
    except Exception:
        _log.warning(
            "middleware.sensitive_mask.reveal_no_redis: Redis unavailable; reveal token cannot be persisted. Returning value without server-side expiry — caller must not cache beyond the displayed value.",
        )
        # Empty-string token signals "no server-side expiry exists" to the
        # client.  expires_in_seconds=0 makes the absence explicit so callers
        # do not rely on a token that was never stored.
        return RevealResponse(token="", value=actual_value, expires_in_seconds=0)  # nosec B106 -- empty-string token on Redis failure is a degrade-to-no-token sentinel, NOT a hardcoded password

    reveal_token = str(uuid.uuid4())
    try:
        await redis.setex(f"sensitive_reveal:{reveal_token}", 30, actual_value)
    finally:
        await redis.aclose()

    return RevealResponse(token=reveal_token, value=actual_value, expires_in_seconds=30)


# ---------------------------------------------------------------------------
# Pipeline graph node masking (FAR-1181)
# ---------------------------------------------------------------------------

# The four credential-bearing node fields are owned by the shared detector
# (core.graph_validator.mask_sentinel) so the masker, the FAR-1374 write gates,
# the expander, and the housekeeping sweep scan the SAME field set.
_GRAPH_NODE_SECRET_FIELDS: tuple[str, ...] = GRAPH_NODE_SECRET_FIELDS


def _mask_env_vars(env: dict[str, Any]) -> dict[str, Any]:
    """Mask one node's ``env_vars``: whole-value for sensitive keys, else value-scan."""
    return {key: (mask_sensitive_value(value) if is_sensitive_env_key(key) else mask_secret_values_in_text(value)) if isinstance(value, str) else value for key, value in env.items()}


def _mask_context_files(contexts: dict[str, Any]) -> dict[str, Any]:
    """Value-scan one node's ``context_files`` entries for embedded secrets."""
    return {key: mask_secret_values_in_text(value) if isinstance(value, str) else value for key, value in contexts.items()}


#: The snapshot resolver's baked resolved-parameter copy. It is not a
#: writable graph field (never accepted on a write), but a snapshot graph node
#: carries it and its values can include a ``parameter_overrides`` secret, so
#: every read of a graph node masks it with the same deep-config masker.
_RESOLVED_PARAMETERS_KEY = "_resolved_parameters"


def _masked_node_fields(node: dict[str, Any]) -> dict[str, Any]:
    """Build the masked copy of *node* (raises only if a shipped masker raises)."""
    masked = dict(node)
    env = node.get("env_vars")
    if isinstance(env, dict):
        masked["env_vars"] = _mask_env_vars(env)
    contexts = node.get("context_files")
    if isinstance(contexts, dict):
        masked["context_files"] = _mask_context_files(contexts)
    for field in ("composite_parameter_values", "parameter_overrides"):
        values = node.get(field)
        if isinstance(values, dict):
            masked[field] = mask_config_json(values)
    if _RESOLVED_PARAMETERS_KEY in node:
        resolved = node[_RESOLVED_PARAMETERS_KEY]
        # Fail closed: the resolver always writes a dict, so any other shape is
        # corrupt and must not leak through the read path unmasked.
        masked[_RESOLVED_PARAMETERS_KEY] = mask_config_json(resolved) if isinstance(resolved, dict) else SENSITIVE_VALUE_MASK
    return masked


def _scrub_node_secrets(node: dict[str, Any]) -> dict[str, Any]:
    """Fail-closed wholesale scrub of every credential-bearing node field."""
    scrubbed = dict(node)
    for field in _GRAPH_NODE_SECRET_FIELDS:
        values = node.get(field)
        if isinstance(values, dict):
            scrubbed[field] = {key: SENSITIVE_VALUE_MASK for key, value in values.items() if isinstance(key, str)}
    if _RESOLVED_PARAMETERS_KEY in node:
        scrubbed[_RESOLVED_PARAMETERS_KEY] = SENSITIVE_VALUE_MASK
    return scrubbed


def mask_pipeline_graph_node(node: dict[str, Any]) -> dict[str, Any]:
    """Mask credential-bearing fields on a pipeline graph node dict (FAR-1181).

    Returned dict is a NEW object — the caller's ``node`` is never mutated.

    Masking tiers (both reusing the shipped maskers — no new detection logic):
    - Key tier: env var keys matched by :func:`is_sensitive_env_key` get the
      whole value masked; remaining env keys are still scanned by the canonical
      value patterns (an opaque token under a non-sensitive key is masked).
    - Value tier: context file contents and remaining env values pass through
      :func:`mask_secret_values_in_text` (embedded-secret redaction).
    - Deep dicts (``composite_parameter_values``, ``parameter_overrides``) use
      the shipped :func:`mask_config_json` (key tier at every nesting depth,
      plus value tier).
    - A snapshot node's baked ``_resolved_parameters`` read-only copy is masked
      with the same :func:`mask_config_json`, so a resolved value originating
      from ``parameter_overrides`` never reads back in plaintext.

    Fail-closed: if any masker raises, the node's secret-bearing fields are
    scrubbed wholesale (every value replaced with ``SENSITIVE_VALUE_MASK``)
    rather than returned raw.
    """
    try:
        return _masked_node_fields(node)
    except Exception:
        _log.exception("pipeline_graph_node_masking_failed: fail-closed scrub")
        return _scrub_node_secrets(node)


def _scrub_fail_closed(incoming_field: dict[str, Any], stored_field: dict[str, Any]) -> dict[str, Any]:
    """Resolve one flat secret field against its stored counterpart (FAR-1181).

    An incoming value containing ``SENSITIVE_VALUE_MASK`` means "unchanged":
    it resolves to the stored value. A masked echo with NO stored counterpart
    is dropped (fail closed — never persisted, never leaked). Keys absent from
    the incoming field remain removed, so full-replace semantics are preserved
    for non-echo keys.
    """
    merged: dict[str, Any] = {}
    for key, value in incoming_field.items():
        if isinstance(value, str) and SENSITIVE_VALUE_MASK in value:
            restored = stored_field.get(key)
            if restored is not None:
                merged[key] = restored
            # else: mask echo with no stored counterpart — dropped.
        else:
            merged[key] = value
    return merged


def _resolve_mask_echo(node: dict[str, Any], live: dict[str, Any] | None) -> dict[str, Any]:
    """Resolve flat-field (``env_vars`` / ``context_files``) mask echoes against the stored node.

    Each flat ``str`` dict is resolved via :func:`_scrub_fail_closed`. The
    caller's ``node`` is never mutated — a NEW dict is returned.
    """
    updated = dict(node)
    for field in ("env_vars", "context_files"):
        incoming_field = updated.get(field)
        if not isinstance(incoming_field, dict):
            continue
        stored_field = live.get(field) if live is not None else None
        stored_field = stored_field if isinstance(stored_field, dict) else {}
        updated[field] = _scrub_fail_closed(incoming_field, stored_field)
    return updated


def _iter_corrupted_mask_paths(value: Any, path: tuple[str | int, ...]) -> Iterator[tuple[str | int, ...]]:
    """Yield every key path under *value* whose string is a CORRUPTED mask echo.

    Walks dicts and lists so a corrupted mask buried in a deep parameter bag
    (``composite_parameter_values`` / ``parameter_overrides``) or a list element
    is found, not only a top-level string. The detection rule is the single
    shared :func:`farna.core.secret_patterns.is_corrupted_mask_echo`.
    """
    if isinstance(value, str):
        if is_corrupted_mask_echo(value):
            yield path
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from _iter_corrupted_mask_paths(item, (*path, str(key)))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _iter_corrupted_mask_paths(item, (*path, index))


def _reject_corrupted_mask_echoes(node: dict[str, Any]) -> None:
    """Fail closed on a CORRUPTED credential mask anywhere on *node*.

    The exact-substring sentinel detector cannot see a mask whose codepoints
    changed in transit (a truncated run, an altered codepoint, a U+FFFD
    substitution, or a UTF-8 -> legacy code-page mojibake decode), so under the
    graph's full-replace semantics such a value would be accepted as a GENUINE
    caller value and persisted over the stored secret. This scans the four
    credential-bearing fields (:data:`GRAPH_NODE_SECRET_FIELDS`, the same set the
    read-side masker and the sentinel detector share) recursively and raises a
    422 naming each offender instead of letting a corrupted mask through.

    It is the structural sibling of :func:`resolve_and_reject_mask_sentinels`:
    that rejects a FRESH exact sentinel; this rejects a sentinel that is
    recognisably the mask but is no longer exact.
    """
    node_id = str(node.get("id") or "?")
    described: list[str] = []
    for field in GRAPH_NODE_SECRET_FIELDS:
        field_value = node.get(field)
        if field_value is None:
            continue
        for path in _iter_corrupted_mask_paths(field_value, ()):
            rendered = format_mask_sentinel_path(path)
            if rendered:
                described.append(f"sub-node '{node_id}' field '{field}' key '{rendered}'")
            else:
                described.append(f"sub-node '{node_id}' field '{field}' value")
    if not described:
        return
    limit = 5
    sample = "; ".join(described[:limit])
    remaining = len(described) - limit
    if remaining > 0:
        sample += f" (+{remaining} more)"
    raise HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        detail=(
            f"Corrupted credential mask rejected ({CORRUPTED_MASK_ISSUE_CODE}): {sample}. "
            "A value that looks like the read-side mask but is not the exact six-bullet sentinel "
            "(a truncated run, a wrong codepoint, U+FFFD, or a mojibake decode) is refused rather "
            "than stored as a new credential. Re-send the exact mask to keep the stored secret, or "
            "a value with no bullet characters to change it."
        ),
    )


def _merge_node(live: dict[str, Any] | None, incoming: dict[str, Any]) -> dict[str, Any]:
    """Merge ONE incoming node against its stored counterpart (FAR-1181).

    Flat secret fields are resolved by :func:`_resolve_mask_echo`. For the deep
    dicts (``composite_parameter_values`` / ``parameter_overrides``): a dict
    containing a masked echo anywhere is deep-merged against the stored dict
    via the shipped :func:`merge_masked_config_json` (a dict with no stored
    counterpart resolves echoes by dropping them); an echo-free dict is taken
    wholesale (full-replace semantics — no silent resurrection of removed
    keys).
    """
    updated = _resolve_mask_echo(incoming, live)
    for field in ("composite_parameter_values", "parameter_overrides"):
        incoming_field = updated.get(field)
        if not isinstance(incoming_field, dict):
            continue
        stored_field = live.get(field) if live is not None else None
        if _contains_masked_echo(incoming_field):
            base = stored_field if isinstance(stored_field, dict) else {}
            updated[field] = merge_masked_config_json(base, incoming_field)
        # else: echo-free — keep the caller's value wholesale.
    return updated


def merge_masked_graph_nodes(
    incoming_nodes: list[dict[str, Any]],
    stored_nodes: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    """Resolve mask echoes in a full-replace graph write against the stored graph (FAR-1181).

    The graph read path masks ``env_vars`` / ``context_files`` /
    ``composite_parameter_values`` / ``parameter_overrides``
    (:func:`mask_pipeline_graph_node`). A full-replace write round-tripping
    that masked read would otherwise persist the mask literals over the stored
    secrets. Per node (matched by ``id``), :func:`_merge_node` resolves the
    echoes against the stored node — see its docstring for the per-field
    rules. Non-dict entries pass through untouched.

    Before any resolve/replace decision, each incoming node is scanned for a
    CORRUPTED mask echo (:func:`_reject_corrupted_mask_echoes`): a value that
    looks like the read-side mask but is not the exact canonical sentinel
    (truncated, a wrong codepoint, U+FFFD, or a mojibake decode) is rejected
    with a 422 rather than persisted as a new credential.
    """
    stored_by_id: dict[str, dict[str, Any]] = {}
    for stored_node in stored_nodes or []:
        if isinstance(stored_node, dict) and stored_node.get("id") is not None:
            stored_by_id[str(stored_node["id"])] = stored_node

    resolved: list[dict[str, Any]] = []
    for node in incoming_nodes:
        if not isinstance(node, dict):
            resolved.append(node)
            continue
        # FAR-3206: fail closed on a corrupted mask BEFORE any resolve/replace
        # decision — a value that looks like the mask but is not the exact
        # sentinel (truncated / altered / U+FFFD / mojibake) must never be taken
        # as a genuine new credential and persisted over the stored secret.
        _reject_corrupted_mask_echoes(node)
        live = stored_by_id.get(str(node["id"])) if node.get("id") is not None else None
        resolved.append(_merge_node(live, node))
    return resolved


def resolve_and_reject_mask_sentinels(
    incoming_nodes: list[dict[str, Any]],
    stored_nodes: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    """Resolve masked echoes against the stored graph, then fail closed on a
    sentinel the resolve could not map to a stored value (FAR-1374).

    Ordering is load-bearing: :func:`merge_masked_graph_nodes` runs FIRST, so
    a round-trip of a masked read passes (each echo resolves to the stored raw
    value) while a freshly client-supplied sentinel — one with no stored
    counterpart — is refused with 422 instead of being silently dropped.

    Two detection passes, one shared substring rule
    (:func:`farna.core.graph_validator.mask_sentinel.find_mask_sentinel_values`,
    the ``SENSITIVE_VALUE_MASK in value`` primitive):

    - the RESOLVED graph is scanned for sentinels that SURVIVED the merge
      (non-conforming shapes the merge passes through, and degraded stored rows
      whose sentinel the merge restores);
    - the INCOMING graph is scanned for sentinels the merge could not resolve
      (no stored counterpart — merge drops the key, this rejects the request).

    Returns the resolved nodes for the caller to persist. Raises
    HTTP 422 naming each offending sub-node, field, and key.

    Used by every composite-template write entry: ``POST /composite-templates``,
    ``PATCH``, the editor ``PUT``, and ``save-as-composite``.
    """
    resolved = merge_masked_graph_nodes(incoming_nodes, stored_nodes)

    findings = find_mask_sentinel_values(resolved)
    seen = {(f.node_id, f.field, f.path) for f in findings}
    for finding in find_unresolved_mask_sentinels(incoming_nodes, stored_nodes):
        key = (finding.node_id, finding.field, finding.path)
        if key not in seen:
            findings.append(finding)
            seen.add(key)

    if findings:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=(f"Masked credential placeholder rejected ({MASK_SENTINEL_ISSUE_CODE}): {format_mask_sentinel_detail(findings)}. The mask sentinel is a read-side rendering only and is never stored — re-enter the real credential value before saving."),
        )
    return resolved
