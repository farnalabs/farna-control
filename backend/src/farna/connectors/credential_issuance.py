from __future__ import annotations

import hashlib
import uuid
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, TypeGuard

from farna.util.coded_error import CodedValueError

CREDENTIAL_CLASS_STATIC = "static"
CREDENTIAL_CLASS_SHORT_LIVED = "short_lived"
CREDENTIAL_CLASSES: frozenset[str] = frozenset({CREDENTIAL_CLASS_STATIC, CREDENTIAL_CLASS_SHORT_LIVED})

AGENT_IDENTITY_HEADER = "Farna-Agent-Identity"
AGENT_IDENTITY_TRAILER = "Farna-Agent-Identity"
UNPINNED_AGENT_VERSION = "unpinned"
CONNECTOR_CREDENTIAL_TTL_SECONDS = 3600

GITHUB_APP_ID_CONFIG_KEY = "github_app_id"
GITHUB_INSTALLATION_ID_CONFIG_KEY = "github_installation_id"
GITHUB_APP_PRIVATE_KEY_CREDENTIAL = "app_private_key"

_FORBIDDEN_IDENTITY_CHARS = ("\r", "\n", "\x00")


class ConnectorCredentialScopeError(CodedValueError):
    pass


def _clean_identity_part(value: Any, field_name: str) -> str:
    text = str(value).strip() if value is not None else ""
    if not text:
        raise ValueError(f"agent identity {field_name} must be non-empty")
    if any(bad in text for bad in _FORBIDDEN_IDENTITY_CHARS):
        raise ValueError(f"agent identity {field_name} must be a single-line value")
    return text


@dataclass(frozen=True)
class AgentIdentity:
    organisation_id: str
    pipeline_id: str
    node_id: str
    agent_version: str

    def __post_init__(self) -> None:
        for field_name in ("organisation_id", "pipeline_id", "node_id", "agent_version"):
            object.__setattr__(
                self,
                field_name,
                _clean_identity_part(getattr(self, field_name), field_name),
            )

    @property
    def canonical(self) -> str:
        return f"{self.organisation_id}/{self.pipeline_id}/{self.node_id}/{self.agent_version}"

    @property
    def digest(self) -> str:
        return hashlib.sha256(self.canonical.encode("utf-8")).hexdigest()

    @property
    def header_value(self) -> str:
        return self.canonical

    def to_dict(self) -> dict[str, str]:
        return {
            "organisation_id": self.organisation_id,
            "pipeline_id": self.pipeline_id,
            "node_id": self.node_id,
            "agent_version": self.agent_version,
            "canonical": self.canonical,
            "digest": self.digest,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any] | None) -> AgentIdentity | None:
        if not isinstance(raw, Mapping):
            return None
        try:
            return cls(
                organisation_id=str(raw["organisation_id"]),
                pipeline_id=str(raw["pipeline_id"]),
                node_id=str(raw["node_id"]),
                agent_version=str(raw["agent_version"]),
            )
        except (KeyError, TypeError, ValueError):
            return None


def agent_identity_for_node(
    *,
    organisation_id: str | uuid.UUID,
    pipeline_id: str | uuid.UUID,
    node_id: str,
    agent_version: str | uuid.UUID | None,
) -> AgentIdentity:
    version_text = str(agent_version).strip() if agent_version is not None else ""
    return AgentIdentity(
        organisation_id=str(organisation_id),
        pipeline_id=str(pipeline_id),
        node_id=str(node_id),
        agent_version=version_text or UNPINNED_AGENT_VERSION,
    )


def _version_text(agent_version: Any) -> str | None:
    if agent_version is None:
        return None
    raw = getattr(agent_version, "id", None)
    if raw is None:
        raw = agent_version
    text = str(raw).strip()
    return text or None


def agent_identities_for_nodes(
    *,
    organisation_id: str | uuid.UUID,
    pipeline_id: str | uuid.UUID,
    nodes: Sequence[Mapping[str, Any]],
    agent_versions_by_node: Mapping[str, Any] | None = None,
) -> dict[str, AgentIdentity]:
    versions = agent_versions_by_node or {}
    identities: dict[str, AgentIdentity] = {}
    for node in nodes:
        if not isinstance(node, Mapping):
            continue
        raw_node_id = node.get("id")
        if raw_node_id is None:
            continue
        node_id = str(raw_node_id)
        identities[node_id] = agent_identity_for_node(
            organisation_id=organisation_id,
            pipeline_id=pipeline_id,
            node_id=node_id,
            agent_version=_version_text(versions.get(node_id)),
        )
    return identities


def _is_sequence(value: Any) -> TypeGuard[Sequence[Any]]:
    return isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray))


def _collect_pin_recordings(
    pins: Any,
    version_by_node: dict[str, str],
    recorded_by_node: dict[str, AgentIdentity],
) -> None:
    if not isinstance(pins, Mapping):
        return
    pin_nodes = pins.get("nodes")
    if not isinstance(pin_nodes, Mapping):
        return
    for raw_node_id, entry in pin_nodes.items():
        if not isinstance(entry, Mapping):
            continue
        node_id = str(raw_node_id)
        version = entry.get("agent_version_id")
        if version:
            version_by_node[node_id] = str(version)
        recorded = AgentIdentity.from_dict(entry.get("agent_identity"))
        if recorded is not None:
            recorded_by_node[node_id] = recorded


def _collect_binding_recordings(
    bindings: Any,
    recorded_by_node: dict[str, AgentIdentity],
) -> list[str]:
    binding_node_ids: list[str] = []
    if not _is_sequence(bindings):
        return binding_node_ids
    for entry in bindings:
        if not isinstance(entry, Mapping):
            continue
        raw_node_id = entry.get("node_id")
        if raw_node_id is None:
            continue
        node_id = str(raw_node_id)
        binding_node_ids.append(node_id)
        recorded = AgentIdentity.from_dict(entry.get("agent_identity"))
        if recorded is not None:
            recorded_by_node[node_id] = recorded
    return binding_node_ids


def _graph_node_ids(graph: Any) -> list[str]:
    if not isinstance(graph, Mapping):
        return []
    nodes = graph.get("nodes")
    if not _is_sequence(nodes):
        return []
    return [str(node["id"]) for node in nodes if isinstance(node, Mapping) and node.get("id") is not None]


def _resolve_identity(
    node_id: str,
    *,
    organisation_id: Any,
    pipeline_id: Any,
    recorded_by_node: Mapping[str, AgentIdentity],
    version_by_node: Mapping[str, str],
) -> AgentIdentity:
    recorded = recorded_by_node.get(node_id)
    if recorded is not None:
        return recorded
    return agent_identity_for_node(
        organisation_id=organisation_id,
        pipeline_id=pipeline_id,
        node_id=node_id,
        agent_version=version_by_node.get(node_id),
    )


def agent_identities_from_snapshot(snapshot: Any) -> dict[str, AgentIdentity]:
    organisation_id = getattr(snapshot, "organisation_id", None)
    pipeline_id = getattr(snapshot, "pipeline_id", None)
    if organisation_id is None or pipeline_id is None:
        return {}
    version_by_node: dict[str, str] = {}
    recorded_by_node: dict[str, AgentIdentity] = {}
    _collect_pin_recordings(getattr(snapshot, "agent_pins_json", None), version_by_node, recorded_by_node)
    binding_node_ids = _collect_binding_recordings(getattr(snapshot, "connector_bindings_json", None), recorded_by_node)
    ordered_node_ids = _graph_node_ids(getattr(snapshot, "graph_json", None))
    ordered_node_ids.extend(binding_node_ids)
    ordered_node_ids.extend(recorded_by_node)
    ordered_node_ids.extend(version_by_node)
    identities: dict[str, AgentIdentity] = {}
    for node_id in ordered_node_ids:
        if node_id not in identities:
            identities[node_id] = _resolve_identity(
                node_id,
                organisation_id=organisation_id,
                pipeline_id=pipeline_id,
                recorded_by_node=recorded_by_node,
                version_by_node=version_by_node,
            )
    return identities


def _non_blank_config_value(config_json: Mapping[str, Any], key: str) -> bool:
    raw = config_json.get(key)
    return raw is not None and bool(str(raw).strip())


def github_app_config_present(config_json: Mapping[str, Any] | None) -> bool:
    if not isinstance(config_json, Mapping):
        return False
    return _non_blank_config_value(config_json, GITHUB_APP_ID_CONFIG_KEY) and _non_blank_config_value(
        config_json,
        GITHUB_INSTALLATION_ID_CONFIG_KEY,
    )


def connector_credential_class(
    connector_type_id: str | None,
    config_json: Mapping[str, Any] | None,
) -> str:
    if str(connector_type_id or "").strip().lower() == "github" and github_app_config_present(config_json):
        return CREDENTIAL_CLASS_SHORT_LIVED
    return CREDENTIAL_CLASS_STATIC


@dataclass(frozen=True)
class ConnectorCredentialRequest:
    identity: AgentIdentity
    capability_scope: Mapping[str, Any] = field(default_factory=dict)
    operation: str = "query"
    resources: tuple[str, ...] = ()
    filters: Mapping[str, Any] = field(default_factory=dict)
    data: Mapping[str, Any] = field(default_factory=dict)
    ttl_seconds: int = CONNECTOR_CREDENTIAL_TTL_SECONDS


@dataclass(frozen=True)
class IssuedConnectorCredential:
    issuer: str
    credential_class: str
    secret: str = field(repr=False, compare=False)
    expires_at: datetime | None = None
    scopes: Mapping[str, Any] = field(default_factory=dict)
    revocation_supported: bool = True

    def __post_init__(self) -> None:
        if self.credential_class not in CREDENTIAL_CLASSES:
            raise ValueError(f"invalid credential_class {self.credential_class!r}")
        if not self.secret:
            raise ValueError("issued credential secret must be non-empty")


_run_agent_identities_cv: ContextVar[Mapping[str, AgentIdentity] | None] = ContextVar(
    "_run_agent_identities",
    default=None,
)


def set_run_agent_identities(identities: Mapping[str, AgentIdentity] | None) -> None:
    _run_agent_identities_cv.set(identities or None)


@contextmanager
def run_agent_identities(identities: Mapping[str, AgentIdentity] | None) -> Iterator[None]:
    """Bind the run's agent identities for the duration of the block."""
    token = _run_agent_identities_cv.set(identities or None)
    try:
        yield
    finally:
        _run_agent_identities_cv.reset(token)


def current_agent_identity(node_id: str) -> AgentIdentity | None:
    identities = _run_agent_identities_cv.get()
    if not identities:
        return None
    return identities.get(str(node_id))
