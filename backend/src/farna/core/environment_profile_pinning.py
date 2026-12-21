"""Per-node environment-profile resolution, pinning and runtime digest helpers."""

from __future__ import annotations

import hashlib
import json
import uuid
from contextvars import ContextVar, Token
from dataclasses import dataclass
from typing import Any

from farna.core.team_visibility import environment_profile_team_mismatch

NODE_ENVIRONMENT_PROFILE_BINDING_FLAG = "node_environment_profile_binding"

ENVIRONMENT_PROFILE_PIN_SCHEMA_VERSION = 1
ENVIRONMENT_PROFILE_PINS_SCHEMA_VERSION = ENVIRONMENT_PROFILE_PIN_SCHEMA_VERSION

RESOLVED_ENVIRONMENT_PROFILE_FIELD = "_resolved_environment_profile_id"
ENVIRONMENT_PROFILE_SCOPE_SOURCE_FIELD = "_environment_profile_scope_source"

NODE_ENV_PROFILE_INVALID = "node_environment_profile_invalid"
PIPELINE_ENV_PROFILE_INVALID = "pipeline_environment_profile_invalid"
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


def _profile_id_text(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, uuid.UUID):
        return str(value)
    text = str(value).strip()
    return text or None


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
