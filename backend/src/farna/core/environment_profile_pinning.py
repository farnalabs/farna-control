"""Per-node environment-profile resolution, pinning and runtime digest helpers."""

from __future__ import annotations

import hashlib
import json
import uuid
from contextvars import ContextVar, Token
from dataclasses import dataclass
from typing import Any, Literal

from farna.core.team_visibility import ENVIRONMENT_PROFILE_TEAM_MISMATCH, environment_profile_team_mismatch
from farna.db.models.snapshot_agent_pin import NODE_AGENT_VERSION_INVALID
from farna.util.uuid import canonical_uuid_text

NODE_ENVIRONMENT_PROFILE_BINDING_FLAG = "node_environment_profile_binding"

ENVIRONMENT_PROFILE_PIN_SCHEMA_VERSION = 1
ENVIRONMENT_PROFILE_PINS_SCHEMA_VERSION = ENVIRONMENT_PROFILE_PIN_SCHEMA_VERSION

RESOLVED_ENVIRONMENT_PROFILE_FIELD = "_resolved_environment_profile_id"
ENVIRONMENT_PROFILE_SCOPE_SOURCE_FIELD = "_environment_profile_scope_source"

NODE_ENV_PROFILE_INVALID = "node_environment_profile_invalid"
PIPELINE_ENV_PROFILE_INVALID = "pipeline_environment_profile_invalid"
NODE_ENVIRONMENT_PROFILE_BINDING_DISABLED = "node_environment_profile_binding_disabled"
ENVIRONMENT_PROFILE_PIN_MISMATCH = "environment_profile_pin_mismatch"

_RUNTIME_DIGEST_FIELDS: tuple[str, ...] = (
    "provider_type",
    "image_ref",
    "capabilities_json",
    "config_json",
    "network_policy",
    "max_node_seconds",
    "secret_refs_json",
    "persistence_policy",
    "initialisation_strategy",
)


class EnvironmentProfileBindingError(ValueError):
    """A declared environment-profile binding failed to resolve at write/mint time."""

    def __init__(self, message: str, *, error_code: str = NODE_ENV_PROFILE_INVALID) -> None:
        self.error_code = error_code
        super().__init__(f"{error_code}: {message}" if not message.startswith(f"{error_code}:") else message)


class AgentVersionBindingError(EnvironmentProfileBindingError):
    """A node's pinned agent version failed to resolve or validate at write/mint time.

    Subclasses :class:`EnvironmentProfileBindingError` so every surface that
    already maps a typed snapshot-binding fault to HTTP 422 / MCP
    ``validation_failed`` handles agent-version pins with the same contract.
    """

    def __init__(self, message: str, *, error_code: str = NODE_AGENT_VERSION_INVALID) -> None:
        super().__init__(message, error_code=error_code)


def _normalise(value: Any) -> Any:
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, dict):
        return {str(key): _normalise(item) for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))}
    if isinstance(value, (list, tuple)):
        return [_normalise(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def canonical_profile_runtime_digest(profile: Any) -> str:
    """SHA-256 over the canonical runtime-relevant fields of an environment profile."""
    payload = {name: _normalise(getattr(profile, name, None)) for name in _RUNTIME_DIGEST_FIELDS}
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def parse_environment_profile_pins(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    leaves = raw.get("leaves")
    if not isinstance(leaves, dict):
        return None
    return raw


def leaf_pin_for_node(pins: Any, node_id: str) -> dict[str, Any] | None:
    parsed = parse_environment_profile_pins(pins)
    if parsed is None:
        return None
    entry = parsed["leaves"].get(str(node_id))
    return entry if isinstance(entry, dict) else None


def resolve_effective_profile_scope(
    *,
    node_profile_id: Any,
    enclosing_scope: tuple[str | None, str | None] | None,
    pipeline_default_profile_id: Any,
) -> tuple[str | None, str | None]:
    """Resolve effective profile id and scope source by documented precedence."""
    own = _profile_id_text(node_profile_id)
    if own is not None:
        return own, "node"
    if enclosing_scope is not None and enclosing_scope[0] is not None:
        return enclosing_scope[0], enclosing_scope[1]
    default = _profile_id_text(pipeline_default_profile_id)
    if default is not None:
        return default, "pipeline_default"
    return None, None


def canonical_profile_id_text(value: Any) -> str | None:
    """Return the canonical UUID text for a profile id; preserve unknown text.

    FAR-3512 review: template/import JSON can spell a UUID uppercase, braced or
    padded. Reference guards look rows up by canonical ``str(uuid.UUID)`` so a
    non-canonical spelling must normalise to the same key or the guard misses a
    live reference. Non-UUID text is preserved (stripped) so malformed
    references are still reported rather than silently dropped.
    """
    return canonical_uuid_text(value)


def _profile_id_text(value: Any) -> str | None:
    return canonical_profile_id_text(value)


def _binding_node_field(node: Any, field_name: str) -> Any:
    if isinstance(node, dict):
        return node.get(field_name)
    return getattr(node, field_name, None)


BindingWriteMode = Literal["pipeline", "composite_template"]


async def validate_node_environment_profile_bindings(  # NOSONAR S3776 - ordered validation contract across node types, workspaces and nested composites
    session: Any,
    nodes: list[Any],
    org_id: uuid.UUID,
    pipeline_owner_team_id: uuid.UUID | None,
    *,
    mode: BindingWriteMode = "pipeline",
) -> None:
    """Validate declared per-node/composite environment-profile bindings.

    Shared by the REST/MCP/template writers, workflow import and collection
    install. Raises :class:`EnvironmentProfileBindingError` so every caller can
    translate it to its own typed surface (HTTP 422 / MCP validation_failed /
    queued trigger refusal). Checks, in order: node type, feature flag,
    same-organisation live profile existence, and team visibility.

    Composite nodes are resolved recursively through their referenced
    ``CompositeTemplate.sub_pipeline_graph_json`` rows and every sub-node
    (including nested composites) is validated against the CONSUMING
    pipeline's owner team — a template saved under another team context must
    not smuggle a team-private profile into a different team's graph.

    ``mode="composite_template"`` validates an org-wide composite template
    write: the caller must pass ``pipeline_owner_team_id=None`` (templates
    have no owner team, so team-private profiles are refused), and the
    server-reserved ``_resolved_environment_profile_id`` stamp is rejected at
    the template writer's edge. Traversal of nested composite templates and
    the profile/team visibility checks are identical to pipeline writes so the
    two surfaces cannot drift.
    """
    from sqlalchemy import select

    from farna.core.feature_flags import resolve_node_environment_profile_binding
    from farna.db.crud.team_scope import team_blind_org_scope
    from farna.db.models.composite_template import CompositeTemplate
    from farna.db.models.environment_profile import EnvironmentProfile

    all_nodes: list[Any] = []
    queue: list[Any] = list(nodes or [])
    seen_template_ids: set[uuid.UUID] = set()
    while queue:
        node = queue.pop(0)
        if node is None:
            continue
        if mode == "composite_template" and isinstance(node, dict) and RESOLVED_ENVIRONMENT_PROFILE_FIELD in node:
            node_id = str(node.get("id") or "")
            raise EnvironmentProfileBindingError(
                f"_resolved_environment_profile_id is server-reserved and cannot be supplied by clients (node '{node_id}')",
                error_code=NODE_ENV_PROFILE_INVALID,
            )
        all_nodes.append(node)
        node_type = str(_binding_node_field(node, "node_type") or "")
        raw_ref = _binding_node_field(node, "composite_ref")
        if raw_ref is None:
            raw_ref = _binding_node_field(node, "composite_template_id")
        if node_type != "composite" and raw_ref is None:
            continue
        if raw_ref is None:
            continue
        try:
            template_id = uuid.UUID(str(raw_ref).strip())
        except (AttributeError, TypeError, ValueError):
            continue
        if template_id in seen_template_ids:
            continue
        seen_template_ids.add(template_id)
        template = (
            await session.execute(
                select(CompositeTemplate).where(
                    CompositeTemplate.id == template_id,
                    CompositeTemplate.organisation_id == org_id,
                    CompositeTemplate.deleted_at.is_(None),
                )
            )
        ).scalar_one_or_none()
        if template is None:
            continue
        sub_graph = getattr(template, "sub_pipeline_graph_json", None)
        if not isinstance(sub_graph, dict):
            continue
        sub_nodes = sub_graph.get("nodes")
        if isinstance(sub_nodes, list):
            queue.extend(sub_nodes)

    declared: list[tuple[str, str, Any]] = []
    for node in all_nodes:
        raw_profile = _binding_node_field(node, "environment_profile_id")
        if raw_profile is None:
            continue
        node_id = str(_binding_node_field(node, "id") or "")
        node_type = str(_binding_node_field(node, "node_type") or "")
        if node_type not in ("sandbox_agent", "composite"):
            raise EnvironmentProfileBindingError(
                f"environment_profile_id is only allowed on sandbox_agent and composite nodes (node '{node_id}' is {node_type or 'unknown'})",
                error_code=NODE_ENV_PROFILE_INVALID,
            )
        declared.append((node_id, node_type, raw_profile))
    if not declared:
        return
    if not await resolve_node_environment_profile_binding(org_id=org_id, session=session):
        raise EnvironmentProfileBindingError(
            f"{NODE_ENVIRONMENT_PROFILE_BINDING_DISABLED}: node and composite environment_profile_id bindings require the node_environment_profile_binding feature flag",
            error_code=NODE_ENVIRONMENT_PROFILE_BINDING_DISABLED,
        )
    profile_ids: set[uuid.UUID] = set()
    for node_id, _node_type, raw_profile in declared:
        try:
            profile_ids.add(raw_profile if isinstance(raw_profile, uuid.UUID) else uuid.UUID(str(raw_profile)))
        except (TypeError, ValueError):
            raise EnvironmentProfileBindingError(
                f"{NODE_ENV_PROFILE_INVALID}: node '{node_id}' has an invalid environment_profile_id value",
                error_code=NODE_ENV_PROFILE_INVALID,
            ) from None
    async with team_blind_org_scope(session, org_id):
        rows = (
            (
                await session.execute(
                    select(EnvironmentProfile).where(
                        EnvironmentProfile.id.in_(list(profile_ids)),
                        EnvironmentProfile.organisation_id == org_id,
                        EnvironmentProfile.deleted_at.is_(None),
                    )
                )
            )
            .scalars()
            .all()
        )
    profiles_by_id = {row.id: row for row in rows}
    for node_id, node_type, raw_profile in declared:
        profile_id = raw_profile if isinstance(raw_profile, uuid.UUID) else uuid.UUID(str(raw_profile))
        profile = profiles_by_id.get(profile_id)
        if profile is None:
            raise EnvironmentProfileBindingError(
                f"{NODE_ENV_PROFILE_INVALID}: node '{node_id}' environment_profile_id '{profile_id}' does not resolve to an environment profile in this organisation",
                error_code=NODE_ENV_PROFILE_INVALID,
            )
        if is_environment_profile_team_mismatch(profile, pipeline_owner_team_id):
            if mode == "composite_template":
                detail = f"{ENVIRONMENT_PROFILE_TEAM_MISMATCH}: node '{node_id}' ({node_type}) environment profile '{profile_id}' is team-private and cannot be bound in an org-wide composite template"
            else:
                detail = f"{ENVIRONMENT_PROFILE_TEAM_MISMATCH}: node '{node_id}' ({node_type}) environment profile '{profile_id}' is team-private and not owned by this pipeline's owner team"
            raise EnvironmentProfileBindingError(
                detail,
                error_code=ENVIRONMENT_PROFILE_TEAM_MISMATCH,
            )


def validate_effective_environment_profile_capabilities(  # NOSONAR S3776 - single documented capability/workspace validation contract
    *,
    node_id: str,
    scope_source: str | None,
    node: dict[str, Any],
    profile: Any,
    agent: Any | None,
    transport_cap: int,
) -> None:
    """Validate capability compatibility and wall-clock ceilings for one leaf.

    Mirrors the GraphValidator effective-profile rules so snapshot mint refuses
    an incompatible or over-ceiling per-node/composite/pipeline-default profile
    before any snapshot or run row is persisted.
    """
    error_code = PIPELINE_ENV_PROFILE_INVALID if scope_source == "pipeline_default" else NODE_ENV_PROFILE_INVALID
    if agent is not None:
        required = list(getattr(agent, "required_environment_capabilities", None) or [])
        profile_caps = set(getattr(profile, "capabilities_json", None) or [])
        missing = [cap for cap in required if cap not in profile_caps]
        if missing:
            agent_name = getattr(agent, "name", None) or getattr(agent, "id", "agent")
            raise EnvironmentProfileBindingError(
                f"Agent '{agent_name}' requires capabilities {missing} not declared by EnvironmentProfile '{getattr(profile, 'name', profile)}'",
                error_code=error_code,
            )
    raw_max = getattr(profile, "max_node_seconds", None)
    try:
        max_node_seconds = int(raw_max) if raw_max is not None else None
    except (TypeError, ValueError):
        max_node_seconds = None
    if max_node_seconds is None:
        return
    profile_id = getattr(profile, "id", None) or "unknown"
    if max_node_seconds > transport_cap:
        raise EnvironmentProfileBindingError(
            f"Environment profile {profile_id} max_node_seconds={max_node_seconds} exceeds the run transport ceiling of {transport_cap}s",
            error_code=error_code,
        )
    timeout = node.get("timeout_seconds")
    if timeout is None:
        return
    try:
        parsed_timeout = int(timeout) if not isinstance(timeout, int) else timeout
    except (TypeError, ValueError):
        return
    effective_cap = min(max_node_seconds, transport_cap)
    if parsed_timeout > effective_cap:
        raise EnvironmentProfileBindingError(
            f"Sandbox agent node '{node_id}' timeout_seconds {parsed_timeout} exceeds the selected environment profile capability max_node_seconds={effective_cap}",
            error_code=error_code,
        )


def profile_missing_error(
    *,
    node_id: str,
    effective_profile_id: str,
    scope_source: str | None,
) -> EnvironmentProfileBindingError:
    if scope_source == "pipeline_default":
        return EnvironmentProfileBindingError(
            f"pipeline default environment profile '{effective_profile_id}' does not resolve to a usable same-organisation environment profile (required by sandbox node '{node_id}')",
            error_code=PIPELINE_ENV_PROFILE_INVALID,
        )
    if isinstance(scope_source, str) and scope_source.startswith("composite:"):
        scope_node = scope_source.split(":", 1)[1]
        return EnvironmentProfileBindingError(
            f"composite node '{scope_node}' environment profile '{effective_profile_id}' does not resolve to a usable same-organisation environment profile (required by sandbox node '{node_id}')",
            error_code=NODE_ENV_PROFILE_INVALID,
        )
    return EnvironmentProfileBindingError(
        f"node '{node_id}' environment profile '{effective_profile_id}' does not resolve to a usable same-organisation environment profile",
        error_code=NODE_ENV_PROFILE_INVALID,
    )


def profile_team_mismatch_error(
    *,
    node_id: str,
    effective_profile_id: str,
    scope_source: str | None,
) -> EnvironmentProfileBindingError:
    if scope_source == "pipeline_default":
        return EnvironmentProfileBindingError(
            f"pipeline default environment profile '{effective_profile_id}' is team-private and not owned by this pipeline's owner team (required by sandbox node '{node_id}')",
            error_code=PIPELINE_ENV_PROFILE_INVALID,
        )
    return EnvironmentProfileBindingError(
        f"environment profile '{effective_profile_id}' for sandbox node '{node_id}' (scope {scope_source or 'node'}) is team-private and not owned by this pipeline's owner team",
        error_code=NODE_ENV_PROFILE_INVALID,
    )


def build_pin_entry(
    *,
    effective_profile_id: str | None,
    scope_source: str | None,
    profile_runtime_digest: str | None,
) -> dict[str, Any]:
    return {
        "effective_profile_id": effective_profile_id,
        "scope_source": scope_source,
        "profile_runtime_digest": profile_runtime_digest,
    }


@dataclass(frozen=True)
class NodeProfileBindingContext:
    node_id: str | None
    effective_profile_id: str | None
    scope_source: str | None
    pinned_digest: str | None
    has_pin: bool


_node_profile_binding_cv: ContextVar[NodeProfileBindingContext | None] = ContextVar("node_environment_profile_binding", default=None)
_run_environment_profile_pins_cv: ContextVar[dict[str, Any] | None] = ContextVar("run_environment_profile_pins", default=None)


def get_node_profile_binding_context() -> NodeProfileBindingContext | None:
    return _node_profile_binding_cv.get()


def set_node_profile_binding_context(context: NodeProfileBindingContext | None) -> Token[NodeProfileBindingContext | None]:
    return _node_profile_binding_cv.set(context)


def reset_node_profile_binding_context(token: Token[NodeProfileBindingContext | None]) -> None:
    _node_profile_binding_cv.reset(token)


def get_run_environment_profile_pins() -> dict[str, Any] | None:
    return _run_environment_profile_pins_cv.get()


def set_run_environment_profile_pins(pins: Any) -> None:
    _run_environment_profile_pins_cv.set(pins if isinstance(pins, dict) else None)


def is_environment_profile_team_mismatch(profile: Any, pipeline_owner_team_id: uuid.UUID | None) -> bool:
    return environment_profile_team_mismatch(
        getattr(profile, "visibility", None),
        getattr(profile, "owner_team_id", None),
        pipeline_owner_team_id,
    )
