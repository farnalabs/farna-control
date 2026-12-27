"""Systemic ``secret.use`` enforcement and grandfather stamping for org-vault secret references.

Every persisted org-vault secret-reference write compares the effective binding
delta after mask resolution against the stored binding, the caller's effective
permissions and the migration-issued grandfather stamp. A caller without
``secret.use`` may only retain an exact, stamped, unchanged binding (including
an unchanged masked echo) with no delivery-context change; any new binding,
changed key or target, copy/fork/import, publish/rollback introduction, new
version/node/resource or delivery-context change is refused and audited.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import uuid
from collections.abc import Iterable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, TypedDict, Unpack

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from farna.auth.permissions import (
    SECRET_USE_PERMISSION,
    PermissionDenied,
    assert_org_role,
    grants_permit,
)
from farna.core.audit_logger import append_audit_event
from farna.db.models.secret_ref_grandfather import SecretRefGrandfather
from farna.util.uuid import uuid_or_none as _normalise_profile_id

_log = logging.getLogger(__name__)

SURFACE_AGENT_VERSION_SECRET_REF = "agent_version_secret_ref"
SURFACE_PIPELINE_NODE_ENV_VAR = "pipeline_node_env_var"
SURFACE_COMPOSITE_TEMPLATE_NODE_ENV_VAR = "composite_template_node_env_var"
SURFACE_ENVIRONMENT_PROFILE_SECRET_REF = "environment_profile_secret_ref"
SURFACE_SNIPPET_VERSION_BODY = "snippet_version_body"
SURFACE_LIBRARY_PRIMITIVE_CONTENT = "library_primitive_content"

SECRET_USE_DENIED_EVENT = "secret_use_denied"


def key_grant_has_secret_use(role: str, grants: Iterable[str] | None) -> bool:
    """Return whether a minted key holds ``secret.use`` through role bundle or explicit grants."""
    from farna.auth.permissions import SECRET_USE_PERMISSION
    from farna.auth.team_rbac import org_role_level

    return org_role_level(role) >= org_role_level("operator") and (grants is None or SECRET_USE_PERMISSION in grants)


SECRET_RESOLVED_EVENT = "secret_resolved"

_SECRET_TEMPLATE_RE = re.compile(r"^\{\{\s*secrets\.([A-Za-z0-9_.:-]+)\s*\}\}$")
_SECRET_TEMPLATE_ANY_RE = re.compile(r"\{\{\s*secrets\.([A-Za-z0-9_.:-]+)\s*\}\}")
_SECRETREF_PREFIX = "secretref://"
_UNSET: Any = object()


@dataclass(frozen=True)
class SecretUseActor:
    """The acting credential's permission facts for a secret-use decision."""

    organisation_id: uuid.UUID | None
    account_id: uuid.UUID | None
    org_role: str | None
    key_grants: frozenset[str] | None = None
    username: str | None = None
    surface: str = "rest"
    credential: str = "jwt"
    team_id: uuid.UUID | None = None


@dataclass(frozen=True)
class SecretBinding:
    """One exact org-vault secret-reference binding."""

    surface: str
    target: str
    secret_key: str
    node_id: str | None
    delivery_digest: str

    @property
    def identity(self) -> tuple[str, str]:
        return (self.target, self.secret_key)


@dataclass(frozen=True)
class SecretUsePolicy:
    """Outcome-affecting flags for a graph secret-use enforcement call."""

    is_new_resource: bool = False
    copy_or_import: bool = False
    never_grandfather: bool = False
    always_required_reason: str | None = None


_DEFAULT_SECRET_USE_POLICY = SecretUsePolicy()


def actor_from_principal(principal: Any, *, surface: str = "rest") -> SecretUseActor:
    """Build a :class:`SecretUseActor` from a REST/MCP principal-like object."""
    via_api_key = bool(getattr(principal, "via_api_key", False))
    return SecretUseActor(
        organisation_id=getattr(principal, "organisation_id", None),
        account_id=getattr(principal, "account_id", None),
        org_role=getattr(principal, "org_role", None),
        key_grants=getattr(principal, "key_grants", None),
        username=getattr(principal, "username", None),
        surface=surface,
        credential="api_key" if via_api_key else str(getattr(principal, "client_kind", None) or "jwt"),
        team_id=getattr(principal, "team_id", None),
    )


def actor_has_secret_use(actor: SecretUseActor | None) -> bool:
    """Return True only when the actor effectively holds ``secret.use``."""
    if actor is None:
        return False
    try:
        assert_org_role(actor.org_role, "operator", SECRET_USE_PERMISSION, kill_switch_eligible=False)
    except PermissionDenied:
        return False
    return grants_permit(actor.key_grants, SECRET_USE_PERMISSION)


class SecretUseDenied(HTTPException):
    """A 403 refusal raised when a write needs ``secret.use`` and lacks it."""

    def __init__(
        self,
        detail: str,
        *,
        surface: str,
        operation: str,
        resource_type: str,
        resource_id: uuid.UUID | None,
        reason: str,
        bindings: Sequence[SecretBinding],
    ) -> None:
        super().__init__(status_code=status.HTTP_403_FORBIDDEN, detail=detail)
        self.surface = surface
        self.operation = operation
        self.resource_type = resource_type
        self.resource_id = resource_id
        self.reason = reason
        self.bindings = tuple(bindings)


def extract_secret_reference_key(value: Any) -> str | None:
    """Return the bare vault key when *value* is an exact secret reference."""
    if not isinstance(value, str):
        return None
    trimmed = value.strip()
    if trimmed.startswith(_SECRETREF_PREFIX):
        key = trimmed[len(_SECRETREF_PREFIX) :].strip()
        if key and not any(ch.isspace() for ch in key):
            return key
        return None
    match = _SECRET_TEMPLATE_RE.fullmatch(trimmed)
    if match is not None:
        return match.group(1)
    return None


def secret_reference_keys_in_text(value: Any) -> set[str]:
    """Return every ``{{ secrets.KEY }}`` reference key in *value*."""
    if not isinstance(value, str):
        return set()
    return set(_SECRET_TEMPLATE_ANY_RE.findall(value))


def _canonical_digest(payload: Any) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _row_get(row: Any, name: str, default: Any = None) -> Any:
    if isinstance(row, Mapping):
        return row.get(name, default)
    return getattr(row, name, default)


def resolve_effective_agent_secret_refs(chain_children: Sequence[Sequence[Any]]) -> dict[str, str]:
    """Resolve effective ``env_var -> vault key`` across an oldest-to-newest chain."""
    effective: dict[str, str] = {}
    for rows in chain_children:
        for row in rows:
            env_var = str(_row_get(row, "env_var", "") or "")
            if not env_var:
                continue
            mode = _row_get(row, "mode", None) or "include"
            if mode == "remove":
                effective.pop(env_var, None)
                continue
            key = extract_secret_reference_key(_row_get(row, "secret_key", None))
            if key is not None:
                effective[env_var] = key
    return effective


def agent_secret_bindings(effective: Mapping[str, str], *, delivery_digest: str) -> set[SecretBinding]:
    """Build bindings for an effective agent-version secret-ref mapping."""
    return {
        SecretBinding(
            surface=SURFACE_AGENT_VERSION_SECRET_REF,
            target=env_var,
            secret_key=key,
            node_id=None,
            delivery_digest=delivery_digest,
        )
        for env_var, key in effective.items()
    }


def agent_delivery_digest(chain_versions: Sequence[Any], children_by_version: Mapping[uuid.UUID, Any]) -> str:
    """Hash the delivery-relevant fields of an agent version chain (root to leaf)."""
    items: list[dict[str, Any]] = []
    for version in chain_versions:
        version_id = getattr(version, "id", None)
        children = children_by_version.get(version_id) if isinstance(version_id, uuid.UUID) else None
        mcp_rows = getattr(children, "mcp_servers", None) or []
        mcp_ids = sorted(str(_row_get(row, "mcp_server_id", "")) for row in mcp_rows if (_row_get(row, "mode", None) or "include") != "remove")
        snippet_rows = getattr(children, "snippets", None) or []
        snippet_ids = sorted(str(_row_get(row, "snippet_version_id", "")) for row in snippet_rows if (_row_get(row, "mode", None) or "include") != "remove")
        file_rows = getattr(children, "files", None) or []
        file_digests = sorted(f"{_row_get(row, 'path', '')}:{_row_get(row, 'sha256', '')}" for row in file_rows if (_row_get(row, "mode", None) or "include") != "remove")
        items.append(
            {
                "id": str(getattr(version, "id", "")),
                "parent_version_id": str(getattr(version, "parent_version_id", None) or ""),
                "kind": getattr(version, "kind", None),
                "harness": getattr(version, "harness", None),
                "model_class": getattr(version, "model_class", None),
                "model_backend_id": str(getattr(version, "model_backend_id", None) or ""),
                "agent_commands": getattr(version, "agent_commands", None),
                "permissions_json": getattr(version, "permissions_json", None) or {},
                "required_environment_capabilities": list(getattr(version, "required_environment_capabilities", None) or []),
                "mcp_server_ids": mcp_ids,
                "snippet_version_ids": snippet_ids,
                "file_digests": file_digests,
                "prompt_template": getattr(version, "prompt_template", None),
            }
        )
    return _canonical_digest({"surface": SURFACE_AGENT_VERSION_SECRET_REF, "chain": items})


def profile_delivery_payload(profile: Any) -> dict[str, Any] | None:
    """The delivery-relevant fields of an environment profile."""
    if profile is None:
        return None

    def field(name: str, default: Any = None) -> Any:
        if isinstance(profile, Mapping):
            return profile.get(name, default)
        return getattr(profile, name, default)

    return {
        "id": str(field("id", "") or ""),
        "provider_type": field("provider_type"),
        "image_ref": field("image_ref"),
        "config_json": field("config_json", {}) or {},
        "network_policy": field("network_policy"),
        "initialisation_strategy": field("initialisation_strategy"),
        "persistence_policy": field("persistence_policy"),
        "workspace_inputs": field("workspace_inputs", None),
        "max_node_seconds": field("max_node_seconds", None),
    }


def profile_delivery_digest(profile: Any) -> str:
    """Hash an environment profile's delivery context."""
    return _canonical_digest({"surface": SURFACE_ENVIRONMENT_PROFILE_SECRET_REF, "profile": profile_delivery_payload(profile)})


def graph_node_delivery_digest(node: Mapping[str, Any], *, effective_profile: Any, effective_profile_id: Any) -> str:
    """Hash the delivery context of one pipeline/composite graph node."""
    payload = {str(key): value for key, value in node.items() if key not in {"position", "label", "description"}}
    payload["agent_id"] = str(node.get("agent_id") or "")
    payload["environment_profile_id"] = str(effective_profile_id or "")
    payload["environment_profile"] = profile_delivery_payload(effective_profile)
    return _canonical_digest(payload)


async def _load_profiles(session: AsyncSession, org_id: uuid.UUID, ids: set[uuid.UUID]) -> dict[uuid.UUID, Any]:
    if not ids:
        return {}
    from farna.db.models.environment_profile import EnvironmentProfile

    rows = (await session.execute(select(EnvironmentProfile).where(EnvironmentProfile.organisation_id == org_id, EnvironmentProfile.id.in_(list(ids))))).scalars().all()
    return {row.id: row for row in rows}


async def graph_secret_bindings(  # NOSONAR S3776 - one graph secret-binding collection pass over node, env and ref arms
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    nodes: Sequence[Any],
    surface: str,
    default_profile_id: Any = None,
) -> set[SecretBinding]:
    """Collect the exact ``{{ secrets.KEY }}`` bindings carried by graph nodes."""
    has_any_reference = any(isinstance(node, Mapping) and isinstance(node.get("env_vars"), Mapping) and any(extract_secret_reference_key(value) is not None for value in node["env_vars"].values()) for node in nodes)
    if not has_any_reference:
        return set()
    profile_ids: set[uuid.UUID] = set()
    default_pid = _normalise_profile_id(default_profile_id)
    if default_pid is not None:
        profile_ids.add(default_pid)
    for node in nodes:
        if not isinstance(node, Mapping):
            continue
        node_pid = _normalise_profile_id(node.get("environment_profile_id"))
        if node_pid is not None:
            profile_ids.add(node_pid)
    profiles = await _load_profiles(session, org_id, profile_ids)
    bindings: set[SecretBinding] = set()
    for node in nodes:
        if not isinstance(node, Mapping):
            continue
        env = node.get("env_vars")
        if not isinstance(env, Mapping):
            continue
        node_id = str(node.get("id") or "")
        raw_profile = node.get("environment_profile_id")
        effective_id = _normalise_profile_id(raw_profile) or default_pid
        digest = graph_node_delivery_digest(
            node,
            effective_profile=profiles.get(effective_id) if effective_id is not None else None,
            effective_profile_id=effective_id,
        )
        for env_key, value in env.items():
            key = extract_secret_reference_key(value)
            if key is None:
                continue
            bindings.add(
                SecretBinding(
                    surface=surface,
                    target=f"{node_id}:{env_key}",
                    secret_key=key,
                    node_id=node_id or None,
                    delivery_digest=digest,
                )
            )
    return bindings


def environment_profile_secret_bindings(secret_refs: Sequence[Any], *, delivery_digest: str) -> set[SecretBinding]:
    """Build bindings for an environment profile's ``secret_refs_json`` entries."""
    bindings: set[SecretBinding] = set()
    for entry in secret_refs or []:
        if not isinstance(entry, str):
            continue
        key = extract_secret_reference_key(entry) or entry.strip()
        if not key:
            continue
        bindings.add(
            SecretBinding(
                surface=SURFACE_ENVIRONMENT_PROFILE_SECRET_REF,
                target=key,
                secret_key=key,
                node_id=None,
                delivery_digest=delivery_digest,
            )
        )
    return bindings


def snippet_secret_bindings(body: Any) -> set[SecretBinding]:
    """Build bindings for ``{{ secrets.KEY }}`` references inside a snippet body."""
    keys = secret_reference_keys_in_text(body)
    return {
        SecretBinding(
            surface=SURFACE_SNIPPET_VERSION_BODY,
            target=f"body:{key}",
            secret_key=key,
            node_id=None,
            delivery_digest="",
        )
        for key in keys
    }


def _sorted_bindings(bindings: Sequence[SecretBinding]) -> list[dict[str, Any]]:
    ordered = sorted(bindings, key=lambda b: (b.target, b.secret_key))
    return [{"target": b.target, "node_id": b.node_id, "secret_key": b.secret_key} for b in ordered[:50]]


async def _append_secret_use_denied(
    actor: SecretUseActor | None,
    *,
    surface: str,
    operation: str,
    resource_type: str,
    resource_id: uuid.UUID | None,
    reason: str,
    bindings: Sequence[SecretBinding],
    audit_context: Mapping[str, Any] | None,
) -> None:
    payload: dict[str, Any] = {
        "permission": SECRET_USE_PERMISSION,
        "required_role": "operator",
        "actual_role": actor.org_role if actor is not None else None,
        "surface": actor.surface if actor is not None else surface,
        "operation": operation,
        "resource_type": resource_type,
        "resource_id": str(resource_id) if resource_id is not None else None,
        "credential_type": actor.credential if actor is not None else None,
        "credential_identity": actor.username if actor is not None else None,
        "secret_key_names": sorted({b.secret_key for b in bindings}),
        "bindings": _sorted_bindings(bindings),
        "reason": reason,
    }
    if audit_context:
        payload.update({str(k): v for k, v in audit_context.items()})
    _log.warning(
        "secret_use.denied",
        extra={
            "surface": surface,
            "operation": operation,
            "resource_type": resource_type,
            "resource_id": str(resource_id) if resource_id is not None else None,
            "reason": reason,
            "secret_key_names": payload["secret_key_names"],
        },
    )
    if actor is None or actor.organisation_id is None:
        return
    try:
        from farna.core.audit_coverage import audit_session

        async with asynccontextmanager(audit_session)() as session, session.begin():
            from farna.db.rls import set_rls_org, set_rls_user_context

            await set_rls_org(session, actor.organisation_id)
            if actor.account_id is not None:
                await set_rls_user_context(session, actor.account_id, actor.org_role or "")
            await append_audit_event(
                session,
                org_id=actor.organisation_id,
                event_type=SECRET_USE_DENIED_EVENT,
                actor_user_id=actor.account_id,
                resource_type=resource_type,
                resource_id=resource_id,
                payload_json=payload,
            )
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.warning(
            "secret_use.denied_audit_failed",
            extra={"surface": surface, "operation": operation, "resource_id": str(resource_id) if resource_id is not None else None},
            exc_info=True,
        )


async def _load_stamps(session: AsyncSession, *, org_id: uuid.UUID, surface: str, resource_id: uuid.UUID) -> set[tuple[str, str]]:
    try:
        rows = (
            await session.execute(
                select(SecretRefGrandfather.target, SecretRefGrandfather.secret_key).where(
                    SecretRefGrandfather.organisation_id == org_id,
                    SecretRefGrandfather.surface == surface,
                    SecretRefGrandfather.resource_id == resource_id,
                )
            )
        ).all()
    except Exception:
        _log.exception("secret_use.stamp_read_failed", extra={"surface": surface, "resource_id": str(resource_id)})
        return set()
    return {(str(row[0]), str(row[1])) for row in rows}


def _denial_reason(  # NOSONAR S3776 - one denial-reason classification over documented binding delta arms
    *,
    incoming: Sequence[SecretBinding],
    stored: Sequence[SecretBinding],
    stamps: set[tuple[str, str]],
    resource_id: uuid.UUID | None,
    is_new_resource: bool,
    copy_or_import: bool,
    never_grandfather: bool,
) -> str | None:
    if never_grandfather:
        return "cli_apply_never_grandfathered"
    if is_new_resource:
        return "new_resource_requires_secret_use"
    if copy_or_import:
        return "copy_or_import_requires_secret_use"
    stored_by_target: dict[str, SecretBinding] = {}
    for binding in stored:
        stored_by_target.setdefault(binding.target, binding)
    for binding in incoming:
        stored_binding = stored_by_target.get(binding.target)
        if stored_binding is None:
            if any(candidate.secret_key == binding.secret_key for candidate in stored):
                return "secret_target_changed"
            return "new_secret_binding"
        if stored_binding.secret_key != binding.secret_key:
            return "secret_key_changed"
        if resource_id is None or (binding.target, binding.secret_key) not in stamps:
            return "binding_not_grandfathered"
        if binding.delivery_digest != stored_binding.delivery_digest:
            return "delivery_context_changed"
    return None


async def _load_agent_version_ancestor_stamps(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    version_id: uuid.UUID,
) -> set[tuple[str, str]]:
    from farna.db.models.agent_version import AgentVersion

    stamps: set[tuple[str, str]] = set()
    seen: set[uuid.UUID] = {version_id}
    current = version_id
    try:
        while True:
            row = (
                await session.execute(
                    select(AgentVersion.parent_version_id).where(
                        AgentVersion.id == current,
                        AgentVersion.organisation_id == org_id,
                    )
                )
            ).first()
            if row is None:
                break
            parent = row[0]
            if parent is None or parent in seen:
                break
            seen.add(parent)
            stamps |= await _load_stamps(
                session,
                org_id=org_id,
                surface=SURFACE_AGENT_VERSION_SECRET_REF,
                resource_id=parent,
            )
            current = parent
    except Exception:
        _log.exception("secret_use.ancestor_stamp_read_failed", extra={"resource_id": str(version_id)})
    return stamps


async def enforce_secret_use(
    session: AsyncSession,
    *,
    actor: SecretUseActor | None,
    surface: str,
    operation: str,
    resource_type: str,
    resource_id: uuid.UUID | None,
    incoming: set[SecretBinding],
    stored: set[SecretBinding],
    is_new_resource: bool = False,
    copy_or_import: bool = False,
    never_grandfather: bool = False,
    always_required_reason: str | None = None,
    audit_context: Mapping[str, Any] | None = None,
) -> None:
    """Refuse a secret-reference write when the actor lacks ``secret.use`` and the delta is not a grandfathered echo."""
    if actor_has_secret_use(actor):
        return
    if not incoming and always_required_reason is None:
        return
    stamps: set[tuple[str, str]] = set()
    if resource_id is not None and not (is_new_resource or copy_or_import or never_grandfather) and actor is not None and actor.organisation_id is not None:
        stamps = await _load_stamps(session, org_id=actor.organisation_id, surface=surface, resource_id=resource_id)
        if surface == SURFACE_AGENT_VERSION_SECRET_REF:
            stamps |= await _load_agent_version_ancestor_stamps(
                session,
                org_id=actor.organisation_id,
                version_id=resource_id,
            )
    if always_required_reason is not None:
        reason: str | None = always_required_reason
    else:
        reason = _denial_reason(
            incoming=sorted(incoming, key=lambda b: b.identity),
            stored=sorted(stored, key=lambda b: b.identity),
            stamps=stamps,
            resource_id=resource_id,
            is_new_resource=is_new_resource,
            copy_or_import=copy_or_import,
            never_grandfather=never_grandfather,
        )
    if reason is None:
        return
    if actor is None:
        raise SecretUseDenied(
            f"secret_use_required: {operation} requires the 'secret.use' permission ({reason})",
            surface=surface,
            operation=operation,
            resource_type=resource_type,
            resource_id=resource_id,
            reason=reason,
            bindings=sorted(incoming, key=lambda b: b.identity),
        )
    await _append_secret_use_denied(
        actor,
        surface=surface,
        operation=operation,
        resource_type=resource_type,
        resource_id=resource_id,
        reason=reason,
        bindings=sorted(incoming, key=lambda b: b.identity),
        audit_context=audit_context,
    )
    keys = ", ".join(sorted({b.secret_key for b in incoming}))
    raise SecretUseDenied(
        f"secret_use_required: {operation} requires the 'secret.use' permission ({reason}); secret keys: {keys}",
        surface=surface,
        operation=operation,
        resource_type=resource_type,
        resource_id=resource_id,
        reason=reason,
        bindings=sorted(incoming, key=lambda b: b.identity),
    )


async def record_secret_ref_stamps(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    surface: str,
    resource_id: uuid.UUID | None,
    bindings: set[SecretBinding],
) -> None:
    """Synchronise grandfather/approval stamps for a resource's effective bindings."""
    if resource_id is None:
        return
    desired = {(binding.target, binding.secret_key) for binding in bindings}
    try:
        rows = (
            (
                await session.execute(
                    select(SecretRefGrandfather).where(
                        SecretRefGrandfather.organisation_id == org_id,
                        SecretRefGrandfather.surface == surface,
                        SecretRefGrandfather.resource_id == resource_id,
                    )
                )
            )
            .scalars()
            .all()
        )
    except Exception:
        _log.exception("secret_use.stamp_sync_read_failed", extra={"surface": surface, "resource_id": str(resource_id)})
        return
    existing: dict[tuple[str, str], SecretRefGrandfather] = {}
    for row in rows:
        identity = (row.target, row.secret_key)
        existing[identity] = row
        if identity not in desired:
            await session.delete(row)
    for target, secret_key in sorted(desired):
        if (target, secret_key) in existing:
            continue
        session.add(
            SecretRefGrandfather(
                organisation_id=org_id,
                surface=surface,
                resource_id=resource_id,
                target=target,
                secret_key=secret_key,
            )
        )
    await session.flush()


class EnforceGraphSecretUseOptions(TypedDict, total=False):
    """Keyword-only options accepted by :func:`enforce_graph_secret_use` (python:S107).

    Grouped behind ``**options: Unpack[EnforceGraphSecretUseOptions]`` so the
    function stays inside the S107 parameter budget without changing a single
    caller: every option keeps its exact name, type and default, and mypy still
    type-checks each keyword at the call site. ``total=False`` models the
    defaults; the body applies them via ``options.get(name, default)``.
    """

    pipeline_default_profile_id: Any
    stored_pipeline_default_profile_id: Any
    policy: SecretUsePolicy
    audit_context: Mapping[str, Any] | None


async def enforce_graph_secret_use(
    session: AsyncSession,
    *,
    actor: SecretUseActor | None,
    org_id: uuid.UUID,
    surface: str,
    resource_id: uuid.UUID | None,
    incoming_nodes: Sequence[Any],
    stored_nodes: Sequence[Any] | None,
    operation: str,
    resource_type: str,
    **options: Unpack[EnforceGraphSecretUseOptions],
) -> set[SecretBinding]:
    """Enforce ``secret.use`` for a graph-node env_vars write and stamp allowed bindings."""
    pipeline_default_profile_id = options.get("pipeline_default_profile_id")
    stored_pipeline_default_profile_id = options.get("stored_pipeline_default_profile_id", _UNSET)
    policy = options.get("policy", _DEFAULT_SECRET_USE_POLICY)
    audit_context = options.get("audit_context")
    unknown_options = set(options) - set(EnforceGraphSecretUseOptions.__annotations__)
    if unknown_options:
        raise TypeError(f"unexpected enforce_graph_secret_use options: {sorted(unknown_options)}")
    incoming = await graph_secret_bindings(
        session,
        org_id=org_id,
        nodes=incoming_nodes,
        surface=surface,
        default_profile_id=pipeline_default_profile_id,
    )
    stored_default_profile_id = pipeline_default_profile_id if stored_pipeline_default_profile_id is _UNSET else stored_pipeline_default_profile_id
    stored = (
        set()
        if policy.is_new_resource or stored_nodes is None
        else await graph_secret_bindings(
            session,
            org_id=org_id,
            nodes=stored_nodes,
            surface=surface,
            default_profile_id=stored_default_profile_id,
        )
    )
    await enforce_secret_use(
        session,
        actor=actor,
        surface=surface,
        operation=operation,
        resource_type=resource_type,
        resource_id=resource_id,
        incoming=incoming,
        stored=stored,
        is_new_resource=policy.is_new_resource,
        copy_or_import=policy.copy_or_import,
        never_grandfather=policy.never_grandfather,
        always_required_reason=policy.always_required_reason,
        audit_context=audit_context,
    )
    if resource_id is not None and (incoming or stored):
        await record_secret_ref_stamps(
            session,
            org_id=org_id,
            surface=surface,
            resource_id=resource_id,
            bindings=incoming,
        )
    return incoming


async def record_graph_secret_ref_stamps(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    surface: str,
    resource_id: uuid.UUID | None,
    nodes: Sequence[Any],
    pipeline_default_profile_id: Any = None,
) -> None:
    """Record stamps for a newly created graph resource after its id exists."""
    if resource_id is None:
        return
    bindings = await graph_secret_bindings(
        session,
        org_id=org_id,
        nodes=nodes,
        surface=surface,
        default_profile_id=pipeline_default_profile_id,
    )
    if not bindings:
        return
    await record_secret_ref_stamps(
        session,
        org_id=org_id,
        surface=surface,
        resource_id=resource_id,
        bindings=bindings,
    )


async def _agent_version_secret_keys(session: AsyncSession, *, org_id: uuid.UUID, version_id: uuid.UUID) -> set[str]:
    from farna.db.models.agent_version import AgentVersion, AgentVersionSecretRef

    seen: set[uuid.UUID] = set()
    cursor: uuid.UUID | None = version_id
    versions: list[AgentVersion] = []
    while cursor is not None and cursor not in seen:
        seen.add(cursor)
        row = (await session.execute(select(AgentVersion).where(AgentVersion.id == cursor, AgentVersion.organisation_id == org_id))).scalar_one_or_none()
        if row is None:
            break
        versions.append(row)
        parent = row.parent_version_id
        cursor = parent if isinstance(parent, uuid.UUID) else None
    if not versions:
        return set()
    refs = (
        (
            await session.execute(
                select(AgentVersionSecretRef).where(
                    AgentVersionSecretRef.organisation_id == org_id,
                    AgentVersionSecretRef.agent_version_id.in_([v.id for v in versions]),
                )
            )
        )
        .scalars()
        .all()
    )
    by_version: dict[uuid.UUID, list[Any]] = {}
    for ref_row in refs:
        by_version.setdefault(ref_row.agent_version_id, []).append(ref_row)
    chain_refs = [by_version.get(v.id, []) for v in reversed(versions)]
    return set(resolve_effective_agent_secret_refs(chain_refs).values())


async def _dependent_graph_secret_keys(  # NOSONAR S3776 - one dependent secret-key walk over graph node and template arms
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    profile_id: uuid.UUID,
) -> set[str]:
    """Collect secret keys on graphs that inherit *profile_id*."""
    from farna.db.models.agent import Agent
    from farna.db.models.composite_template import CompositeTemplate
    from farna.db.models.pipeline import Pipeline

    keys: set[str] = set()
    version_ids: set[uuid.UUID] = set()
    templates = {row.id: row.sub_pipeline_graph_json for row in (await session.execute(select(CompositeTemplate).where(CompositeTemplate.organisation_id == org_id))).scalars().all()}
    agent_versions = {str(row[0]): row[1] for row in (await session.execute(select(Agent.id, Agent.current_version_id).where(Agent.organisation_id == org_id))).all()}

    def _collect_from_nodes(nodes: Any, *, inherited_profile: uuid.UUID | None) -> None:
        if not isinstance(nodes, list):
            return
        for node in nodes:
            if not isinstance(node, Mapping):
                continue
            explicit = _normalise_profile_id(node.get("environment_profile_id"))
            effective = explicit if explicit is not None else inherited_profile
            if effective != profile_id:
                continue
            env = node.get("env_vars")
            if isinstance(env, Mapping):
                for value in env.values():
                    key = extract_secret_reference_key(value)
                    if key is not None:
                        keys.add(key)
            raw_version = node.get("agent_version_id")
            version_id = _normalise_profile_id(raw_version)
            if version_id is None:
                raw_agent_id = node.get("agent_id")
                if raw_agent_id is not None:
                    version_id = _normalise_profile_id(agent_versions.get(str(raw_agent_id)))
            if version_id is not None:
                version_ids.add(version_id)
            template_ref = node.get("composite_ref") or node.get("composite_template_id")
            template_id = _normalise_profile_id(template_ref)
            if template_id is not None and template_id in templates:
                _collect_from_nodes(
                    templates[template_id].get("nodes") if isinstance(templates[template_id], Mapping) else None,
                    inherited_profile=profile_id,
                )

    rows = (
        await session.execute(
            select(
                Pipeline.graph_nodes_json,
                Pipeline.environment_profile_id,
            ).where(Pipeline.organisation_id == org_id)
        )
    ).all()
    for nodes, default_profile_id in rows:
        _collect_from_nodes(nodes, inherited_profile=_normalise_profile_id(default_profile_id))

    for graph in templates.values():
        if not isinstance(graph, Mapping):
            continue
        _collect_from_nodes(graph.get("nodes"), inherited_profile=None)
    for version_id in version_ids:
        keys.update(await _agent_version_secret_keys(session, org_id=org_id, version_id=version_id))
    return keys


async def enforce_environment_profile_secret_use(
    session: AsyncSession,
    *,
    actor: SecretUseActor | None,
    org_id: uuid.UUID,
    profile_id: uuid.UUID,
    stored_profile: Any,
    incoming_profile: Mapping[str, Any],
    operation: str,
    never_grandfather: bool = False,
    always_required_reason: str | None = None,
) -> set[SecretBinding]:
    """Enforce ``secret.use`` for an environment profile write (own refs + delivery changes)."""
    stored_refs = list(getattr(stored_profile, "secret_refs_json", None) or [])
    incoming_refs = list(incoming_profile.get("secret_refs_json") or [])
    stored_digest = profile_delivery_digest(stored_profile)
    incoming_digest = profile_delivery_digest(incoming_profile)
    incoming = environment_profile_secret_bindings(incoming_refs, delivery_digest=incoming_digest)
    stored = environment_profile_secret_bindings(stored_refs, delivery_digest=stored_digest)
    if not incoming and not stored and incoming_digest == stored_digest and always_required_reason is None:
        return incoming
    await enforce_secret_use(
        session,
        actor=actor,
        surface=SURFACE_ENVIRONMENT_PROFILE_SECRET_REF,
        operation=operation,
        resource_type="environment_profile",
        resource_id=profile_id,
        incoming=incoming,
        stored=stored,
        never_grandfather=never_grandfather,
        always_required_reason=always_required_reason,
        audit_context={"profile_id": str(profile_id)},
    )
    if incoming_digest != stored_digest and not actor_has_secret_use(actor):
        dependent_keys = await _dependent_graph_secret_keys(session, org_id=org_id, profile_id=profile_id)
        if dependent_keys:
            synthetic = [
                SecretBinding(
                    surface=SURFACE_ENVIRONMENT_PROFILE_SECRET_REF,
                    target=f"profile:{profile_id}:dependent",
                    secret_key=key,
                    node_id=None,
                    delivery_digest=incoming_digest,
                )
                for key in sorted(dependent_keys)
            ]
            if actor is None:
                raise SecretUseDenied(
                    "secret_use_required: environment profile delivery-context change requires the 'secret.use' permission",
                    surface=SURFACE_ENVIRONMENT_PROFILE_SECRET_REF,
                    operation=operation,
                    resource_type="environment_profile",
                    resource_id=profile_id,
                    reason="profile_delivery_context_changed",
                    bindings=synthetic,
                )
            await _append_secret_use_denied(
                actor,
                surface=SURFACE_ENVIRONMENT_PROFILE_SECRET_REF,
                operation=operation,
                resource_type="environment_profile",
                resource_id=profile_id,
                reason="profile_delivery_context_changed",
                bindings=synthetic,
                audit_context={"profile_id": str(profile_id)},
            )
            keys = ", ".join(sorted(dependent_keys))
            raise SecretUseDenied(
                f"secret_use_required: environment profile delivery-context change requires the 'secret.use' permission; dependent secret keys: {keys}",
                surface=SURFACE_ENVIRONMENT_PROFILE_SECRET_REF,
                operation=operation,
                resource_type="environment_profile",
                resource_id=profile_id,
                reason="profile_delivery_context_changed",
                bindings=synthetic,
            )
    await record_secret_ref_stamps(
        session,
        org_id=org_id,
        surface=SURFACE_ENVIRONMENT_PROFILE_SECRET_REF,
        resource_id=profile_id,
        bindings=incoming,
    )
    return incoming


def _iter_content_node_lists(content: Any) -> list[tuple[str, list[Any]]]:
    """Return ``(scope, nodes)`` pairs for node lists embedded in library content."""
    if not isinstance(content, Mapping):
        return []
    pairs: list[tuple[str, list[Any]]] = []
    candidates = (
        ("nodes", content.get("nodes")),
        ("graph_nodes_json", content.get("graph_nodes_json")),
        ("graph_nodes", content.get("graph_nodes")),
    )
    for scope, value in candidates:
        if isinstance(value, list):
            pairs.append((scope, value))
    pipeline = content.get("pipeline")
    if isinstance(pipeline, Mapping) and isinstance(pipeline.get("graph_nodes_json"), list):
        pairs.append(("pipeline.graph_nodes_json", list(pipeline["graph_nodes_json"])))
    bundle = content.get("bundle")
    if isinstance(bundle, Mapping):
        bundle_pipeline = bundle.get("pipeline")
        if isinstance(bundle_pipeline, Mapping) and isinstance(bundle_pipeline.get("graph_nodes_json"), list):
            pairs.append(("bundle.pipeline.graph_nodes_json", list(bundle_pipeline["graph_nodes_json"])))
    return pairs


def library_primitive_secret_bindings(content: Any) -> set[SecretBinding]:  # NOSONAR S3776 - one library primitive binding extraction over content kinds
    """Collect exact secret references from a library primitive's content graphs."""
    bindings: set[SecretBinding] = set()
    for scope, nodes in _iter_content_node_lists(content):
        for node in nodes:
            if not isinstance(node, Mapping):
                continue
            env = node.get("env_vars")
            if not isinstance(env, Mapping):
                continue
            node_id = str(node.get("id") or "")
            digest = _canonical_digest({"surface": SURFACE_LIBRARY_PRIMITIVE_CONTENT, "scope": scope, "node": dict(node)})
            for env_key, value in env.items():
                key = extract_secret_reference_key(value)
                if key is None:
                    continue
                bindings.add(
                    SecretBinding(
                        surface=SURFACE_LIBRARY_PRIMITIVE_CONTENT,
                        target=f"{scope}:{node_id}:{env_key}",
                        secret_key=key,
                        node_id=node_id or None,
                        delivery_digest=digest,
                    )
                )
    return bindings


async def enforce_library_primitive_secret_use(
    session: AsyncSession,
    *,
    actor: SecretUseActor | None,
    org_id: uuid.UUID,
    resource_id: uuid.UUID | None,
    incoming_content: Any,
    stored_content: Any,
    operation: str,
    is_new_resource: bool = False,
    copy_or_import: bool = False,
    always_required_reason: str | None = None,
) -> set[SecretBinding]:
    """Enforce ``secret.use`` for library primitive content graphs."""
    incoming = library_primitive_secret_bindings(incoming_content)
    stored = set() if stored_content is None else library_primitive_secret_bindings(stored_content)
    await enforce_secret_use(
        session,
        actor=actor,
        surface=SURFACE_LIBRARY_PRIMITIVE_CONTENT,
        operation=operation,
        resource_type="library_primitive",
        resource_id=resource_id,
        incoming=incoming,
        stored=stored,
        is_new_resource=is_new_resource,
        copy_or_import=copy_or_import,
        always_required_reason=always_required_reason,
    )
    if resource_id is not None and (incoming or stored):
        await record_secret_ref_stamps(
            session,
            org_id=org_id,
            surface=SURFACE_LIBRARY_PRIMITIVE_CONTENT,
            resource_id=resource_id,
            bindings=incoming,
        )
    return incoming


async def record_library_primitive_stamps(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    resource_id: uuid.UUID | None,
    content: Any,
) -> None:
    """Record stamps for a newly created library primitive's content refs."""
    if resource_id is None:
        return
    bindings = library_primitive_secret_bindings(content)
    if not bindings:
        return
    await record_secret_ref_stamps(
        session,
        org_id=org_id,
        surface=SURFACE_LIBRARY_PRIMITIVE_CONTENT,
        resource_id=resource_id,
        bindings=bindings,
    )


_AGENT_DELIVERY_UPDATE_FIELDS = frozenset(
    {
        "agent_commands",
        "prompt_template",
        "model_backend_id",
        "parameter_schema_id",
        "token_budget",
        "template_id",
        "connector_type_refs",
        "required_environment_capabilities",
        "schema_profile",
    }
)
_AGENT_DELIVERY_SNAPSHOT_FIELDS = (
    "agent_commands",
    "prompt_template",
    "model_backend_id",
    "parameter_schema_id",
    "token_budget",
    "template_id",
    "connector_type_refs",
    "required_environment_capabilities",
    "schema_profile",
)


def _agent_snapshot_value(agent: Any, field: str) -> Any:
    if agent is None:
        return None
    value = getattr(agent, field, None)
    if field in {"model_backend_id", "parameter_schema_id", "template_id"} and value is not None:
        return str(value)
    return value


def _normalise_agent_update_value(field: str, value: Any) -> Any:
    if field in {"model_backend_id", "parameter_schema_id", "template_id"} and value is not None:
        return str(value)
    return value


def _node_with_agent_fields(node: Mapping[str, Any], fields: Mapping[str, Any]) -> dict[str, Any]:
    updated = dict(node)
    for field in ("agent_commands", "prompt_template", "model_backend_id", "parameter_schema_id", "token_budget", "template_id", "connector_type_refs", "required_environment_capabilities"):
        if field in fields and fields[field] is not None:
            updated[field] = fields[field]
    if "schema_profile" in fields and fields["schema_profile"] is not None:
        updated.setdefault("schema_profile", fields["schema_profile"])
    return updated


def _agent_delivery_nodes(
    nodes: Sequence[Any],
    *,
    agent_id_text: str,
    old_fields: Mapping[str, Any],
    new_fields: Mapping[str, Any],
) -> tuple[list[Any], list[Any], bool]:
    stored_nodes: list[Any] = []
    incoming_nodes: list[Any] = []
    matched = False
    for node in nodes:
        if isinstance(node, Mapping) and str(node.get("agent_id") or "") == agent_id_text:
            stored_nodes.append(_node_with_agent_fields(node, old_fields))
            incoming_nodes.append(_node_with_agent_fields(node, new_fields))
            matched = True
        else:
            stored_nodes.append(node)
            incoming_nodes.append(node)
    return stored_nodes, incoming_nodes, matched


async def enforce_agent_row_secret_use(  # NOSONAR S3776 - one agent-row delivery change enforcement contract over field arms
    session: AsyncSession,
    *,
    actor: SecretUseActor | None,
    org_id: uuid.UUID,
    agent_id: uuid.UUID,
    updates: Mapping[str, Any],
) -> None:
    """Gate a bound legacy Agent-row delivery-context change against graph secret refs."""
    if not any(field in updates for field in _AGENT_DELIVERY_UPDATE_FIELDS):
        return
    from farna.db.models.agent import Agent
    from farna.db.models.composite_template import CompositeTemplate
    from farna.db.models.pipeline import Pipeline

    agent_row = (await session.execute(select(Agent).where(Agent.id == agent_id, Agent.organisation_id == org_id))).scalar_one_or_none()
    snapshot_fields = _AGENT_DELIVERY_SNAPSHOT_FIELDS
    old_fields = {field: _agent_snapshot_value(agent_row, field) for field in snapshot_fields}
    new_fields = dict(old_fields)
    for field in snapshot_fields:
        if field in updates:
            new_fields[field] = _normalise_agent_update_value(field, updates[field])
    if new_fields == old_fields:
        return
    agent_text = str(agent_id)
    rows = (
        await session.execute(
            select(Pipeline.id, Pipeline.graph_nodes_json, Pipeline.environment_profile_id).where(
                Pipeline.organisation_id == org_id,
            )
        )
    ).all()
    for pipeline_id, nodes, default_profile_id in rows:
        if not isinstance(nodes, list):
            continue
        stored_nodes, incoming_nodes, matched = _agent_delivery_nodes(
            nodes,
            agent_id_text=agent_text,
            old_fields=old_fields,
            new_fields=new_fields,
        )
        if not matched:
            continue
        await enforce_graph_secret_use(
            session,
            actor=actor,
            org_id=org_id,
            surface=SURFACE_PIPELINE_NODE_ENV_VAR,
            resource_id=pipeline_id,
            incoming_nodes=incoming_nodes,
            stored_nodes=stored_nodes,
            pipeline_default_profile_id=default_profile_id,
            stored_pipeline_default_profile_id=default_profile_id,
            operation="agent.update",
            resource_type="agent",
            audit_context={"agent_id": agent_text, "pipeline_id": str(pipeline_id)},
        )

    templates = (
        await session.execute(
            select(CompositeTemplate.id, CompositeTemplate.sub_pipeline_graph_json).where(
                CompositeTemplate.organisation_id == org_id,
            )
        )
    ).all()
    for template_id, graph in templates:
        if not isinstance(graph, Mapping):
            continue
        template_nodes = graph.get("nodes")
        if not isinstance(template_nodes, list):
            continue
        stored_nodes, incoming_nodes, matched = _agent_delivery_nodes(
            template_nodes,
            agent_id_text=agent_text,
            old_fields=old_fields,
            new_fields=new_fields,
        )
        if not matched:
            continue
        await enforce_graph_secret_use(
            session,
            actor=actor,
            org_id=org_id,
            surface=SURFACE_COMPOSITE_TEMPLATE_NODE_ENV_VAR,
            resource_id=template_id,
            incoming_nodes=incoming_nodes,
            stored_nodes=stored_nodes,
            pipeline_default_profile_id=None,
            stored_pipeline_default_profile_id=None,
            operation="agent.update",
            resource_type="agent",
            audit_context={"agent_id": agent_text, "template_id": str(template_id)},
        )


async def enforce_snippet_secret_use(
    session: AsyncSession,
    *,
    actor: SecretUseActor | None,
    body: Any,
    operation: str,
    resource_type: str = "snippet_version",
    resource_id: uuid.UUID | None = None,
    never_grandfather: bool = False,
) -> set[SecretBinding]:
    """Refuse a new snippet version body carrying a secret reference without ``secret.use``."""
    incoming = snippet_secret_bindings(body)
    if not incoming:
        return incoming
    await enforce_secret_use(
        session,
        actor=actor,
        surface=SURFACE_SNIPPET_VERSION_BODY,
        operation=operation,
        resource_type=resource_type,
        resource_id=resource_id,
        incoming=incoming,
        stored=set(),
        is_new_resource=resource_id is None,
        never_grandfather=never_grandfather,
    )
    return incoming


async def audit_secret_resolution(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    run_id: str | None,
    node_id: str | None,
    secret_key: str,
    outcome: str,
) -> None:
    """Append a value-free ``secret_resolved`` audit event (best-effort, logged)."""
    run_uuid = _normalise_profile_id(run_id)
    try:
        await append_audit_event(
            session,
            org_id=org_id,
            event_type=SECRET_RESOLVED_EVENT,
            actor_user_id=None,
            resource_type="run" if run_uuid is not None else "secret",
            resource_id=run_uuid,
            payload_json={
                "run_id": str(run_id) if run_id is not None else None,
                "node_id": node_id,
                "secret_key_name": secret_key,
                "outcome": outcome,
            },
        )
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.warning(
            "secret_use.secret_resolved_audit_failed",
            extra={"run_id": run_id, "node_id": node_id, "secret_key_name": secret_key},
            exc_info=True,
        )
