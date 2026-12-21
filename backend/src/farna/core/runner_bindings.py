"""Per-agent Model Backend credential bindings (FAR-592 / D6).

A binding resolves one decrypted Model Backend credential field for a run:
``{backend X, target_env_var="OPENCODE_API_KEY", source_field="api_key"}``.
The resolved credential is bound host-side on the egress broker behind the
per-run broker token; the job container receives only that token.

Standing-credential posture: resolution happens host-side at provision time.
Mitigations: reserved-var exclusion, audit-logged resolutions (never values),
and a real FK so a bound backend cannot be deleted.

The hub driven here is a FRESH, short-lived :class:`ModelBackendHub` per
provisioning — the documented one-instance-per-run contract — resolving ONLY
the referenced backends, decrypting via the secrets backend, and explicitly
disposed via the async context manager (never left to GC).

Pure save-time constraints (name validation, reserved-var exclusion, and the
credential-field surface) live in ``farna.db.runner_binding_constraints``
and are re-exported here for the core users (node_runner dispatch, routes).
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from farna.db.models.environment_profile import EnvironmentProfile
from farna.db.models.model_backend import ModelBackend
from farna.db.runner_binding_constraints import (
    RESERVED_ENV_VAR_PREFIXES,
    RESERVED_ENV_VARS,
    BindingValidationError,
    is_reserved_env_var,
    known_source_fields_for,
    validate_binding_pair,
    validate_target_env_var,
)

if TYPE_CHECKING:
    from farna.binding_snapshot.schema import SlotBindingSnapshot

# Re-exports for core users (node_runner dispatch, routes); ``__all__`` makes
# them explicit under mypy's no-implicit-reexport (strict).
__all__ = [
    "RESERVED_ENV_VARS",
    "RESERVED_ENV_VAR_PREFIXES",
    "AgentBindingResolutionError",
    "BindingValidationError",
    "LocalProviderBindingsRefusedError",
    "ResolvedBinding",
    "is_reserved_env_var",
    "known_source_fields_for",
    "resolve_agent_bindings",
    "validate_binding_pair",
    "validate_target_env_var",
]

_log = logging.getLogger(__name__)

_LOCAL_OPT_IN_KEY = "allow_runner_env_bindings"


class AgentBindingResolutionError(RuntimeError):
    """Provision-time binding resolution failed (retryable config error).

    The D6 rollback trigger reads the rate of the ``sandbox.binding_resolution``
    error code this feeds.
    """

    def __init__(self, message: str, *, backend_id: uuid.UUID | None = None) -> None:
        super().__init__(message)
        self.backend_id = backend_id


class LocalProviderBindingsRefusedError(RuntimeError):
    """The Local (host-subprocess) provider refused a bindings-carrying agent.

    Mirrors the D7 hard-refusal posture: bindings carry standing provider
    credentials, and the Local tier executes on the HOST process (no container
    isolation), so a Local profile without an explicit
    ``config_json.allow_runner_env_bindings`` opt-in MUST refuse at provision
    time — never silently host the standing key.

    Deliberately NOT a subclass of :class:`AgentBindingResolutionError` (which
    is the RETRYABLE resolution failure): a tier refusal is deterministic —
    re-dispatching cannot succeed until the profile is reconfigured — so it
    must not inherit retryable semantics (LSP). The node_runner catch order
    (Local first, then AgentBindingResolutionError) is unchanged.
    """

    def __init__(self, agent_label: str, *, reason: str | None = None) -> None:
        if reason is None:
            reason = (
                "Runner bindings are refused for the Local (host-subprocess) provider tier. "
                f"Agent '{agent_label}' carries bindings and its environment profile is "
                "provider_type 'local' without an explicit opt-in. Set "
                "allow_runner_env_bindings: true in the profile's config_json to opt in, "
                "or choose a container/workspace tier (runner_docker / e2b)."
            )
        super().__init__(reason)


@dataclass(frozen=True)
class ResolvedBinding:
    """One injected env var, resolved at provision time."""

    target_env_var: str
    value: str
    backend_id: uuid.UUID
    source_field: str


async def _profile_opt_in_state(
    session: Any,
    org_uuid: uuid.UUID,
    environment_profile_id: uuid.UUID | None,
    agent_label: str,
) -> tuple[bool, str | None]:
    """Whether the environment profile opts the Local tier into bindings.

    Returns ``(opted_in, refusal_rationale)``. FAIL CLOSED: a provided but
    unresolvable profile cannot prove its tier is container-isolated, so it
    refuses with an honest rationale rather than defaulting to the open
    E2B-default path. A 'local' provider tier requires a strict boolean
    opt-in — a truthy STRING ("true", "1") is NOT an opt-in, so a
    misconfigured string value can never silently host a standing credential.
    """
    env_profile_uuid = _uuid_or_none(environment_profile_id)
    if env_profile_uuid is None:
        return True, None
    profile_rows = await session.execute(
        select(EnvironmentProfile).where(
            EnvironmentProfile.organisation_id == org_uuid,
            EnvironmentProfile.id == env_profile_uuid,
        )
    )
    profile = profile_rows.scalar_one_or_none()
    if profile is None:
        return (
            False,
            (f"Runner bindings refused (fail-closed): agent '{agent_label}' carries bindings but its environment profile '{env_profile_uuid}' could not be resolved for the organisation; refusing binding injection until the profile is fixed (or the bindings removed)."),
        )
    return _profile_opt_in_from_profile(profile, agent_label)


def _profile_opt_in_from_profile(profile: Any, agent_label: str) -> tuple[bool, str | None]:
    """Strict Local-tier opt-in decision from a profile row or frozen profile view."""
    del agent_label
    if str(getattr(profile, "provider_type", "") or "").strip().lower() == "local":
        config = getattr(profile, "config_json", None)
        config_dict = config if isinstance(config, dict) else {}
        return config_dict.get(_LOCAL_OPT_IN_KEY) is True, None
    return True, None


async def _resolve_binding_values(
    secrets_backend: Any,
    bindings: list[Any],
    backends_by_id: dict[uuid.UUID, Any],
) -> tuple[dict[str, str], dict[str, uuid.UUID]]:
    """Decrypt + map each binding to its injected env value.

    FAR-592 (D6 F3 fix): validating PRE-PASS — every binding must map to an
    org-visible backend row before the hub is built (a missing row is a
    typed, non-retried resolution failure instead of a KeyError). FAR-592
    (D6 F4 fix): hub credential-failure shapes (decrypt errors, malformed
    secret JSON handling, backend constructor value errors) escape typed
    instead of crashing the dispatch as a bare ValueError. Names/ids only —
    messages MUST NOT include credential values.
    """
    missing = [binding for binding in bindings if binding.model_backend_id not in backends_by_id]
    if missing:
        raise AgentBindingResolutionError(
            "bound model backend is no longer visible to the organisation",
            backend_id=missing[0].model_backend_id,
        )
    referenced_rows = [backends_by_id[binding.model_backend_id] for binding in bindings]
    resolved: dict[str, str] = {}
    resolved_backend_by_var: dict[str, uuid.UUID] = {}
    try:
        from farna.core.model_backend_hub import ModelBackendHub

        async with ModelBackendHub() as hub:
            await hub.initialise(referenced_rows, secrets_backend=secrets_backend)
            for binding in bindings:
                backend_row = backends_by_id[binding.model_backend_id]
                creds = hub.creds_for(binding.model_backend_id)
                if creds is None:
                    raise AgentBindingResolutionError(
                        f"credentials for model backend '{backend_row.name}' could not be decrypted/fetched — check the secrets backend configuration and the fernet key",
                        backend_id=binding.model_backend_id,
                    )
                if binding.source_field not in creds:
                    raise AgentBindingResolutionError(
                        f"source field '{binding.source_field}' unavailable for model backend '{backend_row.name}'",
                        backend_id=binding.model_backend_id,
                    )
                resolved[str(binding.target_env_var)] = str(creds[binding.source_field])
                resolved_backend_by_var[str(binding.target_env_var)] = binding.model_backend_id
        # Hub explicitly disposed above via the async context manager — never GC.
    except ValueError as exc:
        raise AgentBindingResolutionError(f"credential resolution failed for a bound model backend: {exc}") from exc
    return resolved, resolved_backend_by_var


def _frozen_bindings_for_agent(entry: Mapping[str, Any] | None) -> list[Any]:
    """Rebuild frozen runner bindings from a conformance agent entry."""
    if not isinstance(entry, Mapping):
        return []
    raw = entry.get("runner_bindings")
    if not isinstance(raw, list):
        return []
    bindings: list[Any] = []
    seen_targets: set[str] = set()
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        target = item.get("target_env_var")
        source = item.get("source_field")
        backend_id = _uuid_or_none(item.get("model_backend_id"))
        if not isinstance(target, str) or not target.strip() or not isinstance(source, str) or not source.strip() or backend_id is None:
            continue
        canonical_target = target.strip()
        if canonical_target.upper() in seen_targets:
            continue
        seen_targets.add(canonical_target.upper())
        bindings.append(
            SimpleNamespace(
                target_env_var=canonical_target,
                source_field=source.strip(),
                model_backend_id=backend_id,
            )
        )
    return bindings


def _frozen_backend_rows(  # NOSONAR S3776 - one frozen backend row-selection step over a bound backend map
    frozen_backends: Mapping[str, Mapping[str, Any]],
    bindings: list[Any],
    live_credential_rows: Mapping[uuid.UUID, tuple[bytes | None, str]],
) -> dict[uuid.UUID, Any]:
    """Build hub row views from frozen config plus live credential material."""
    rows: dict[uuid.UUID, Any] = {}
    for binding in bindings:
        backend_id: uuid.UUID = binding.model_backend_id
        if backend_id in rows:
            continue
        metadata = frozen_backends.get(str(backend_id))
        if metadata is None:
            raise AgentBindingResolutionError(
                "bound model backend was not frozen in the run binding snapshot",
                backend_id=backend_id,
            )
        live = live_credential_rows.get(backend_id)
        if live is None:
            raise AgentBindingResolutionError(
                "bound model backend is no longer visible to the organisation",
                backend_id=backend_id,
            )
        credentials_ciphertext, status = live
        if status != "active":
            raise AgentBindingResolutionError(
                f"bound model backend '{metadata.get('name') or backend_id}' is not active (status {status!r}); refusing runner binding injection",
                backend_id=backend_id,
            )
        fallback_ids = metadata.get("fallback_backend_ids")
        default_params = metadata.get("default_params")
        rows[backend_id] = SimpleNamespace(
            id=backend_id,
            name=str(metadata.get("name") or backend_id),
            provider=str(metadata.get("provider") or ""),
            model_id=str(metadata.get("model_id") or ""),
            default_params=dict(default_params) if isinstance(default_params, Mapping) else {},
            credentials_ciphertext=credentials_ciphertext,
            fallback_backend_ids=[str(value) for value in fallback_ids] if isinstance(fallback_ids, list | tuple) else [],
        )
    return rows


async def _resolve_frozen_agent_bindings(  # NOSONAR S3776 - frozen binding resolution contract
    *,
    session_factory: Any,
    org_uuid: uuid.UUID,
    agent_uuid: uuid.UUID,
    environment_profile_id: uuid.UUID | None,
    frozen_snapshot: tuple[SlotBindingSnapshot, ...],
) -> tuple[dict[str, str], dict[str, uuid.UUID]] | None:
    """Resolve runner bindings from the run's immutable binding snapshot.

    Binding definitions, the bound environment profile (including the Local
    opt-in), the agent label and the bound backends' non-secret identity/config
    are frozen. Only credential material is read live (the snapshot never
    stores secrets), and each bound backend must still be active.
    """
    from farna.binding_snapshot import (
        frozen_conformance_agent_entries,
        frozen_environment_profile,
        frozen_runner_binding_backends,
        snapshot_by_slot,
    )
    from farna.core.secrets_backend import create_secrets_backend
    from farna.db.rls import set_rls_execution_context, set_rls_org
    from farna.settings import get_settings

    env_slot = snapshot_by_slot(frozen_snapshot).get("execution_environment")
    entries = frozen_conformance_agent_entries(env_slot)
    entry = entries.get(str(agent_uuid))
    agent_label = str(entry.get("name")) if isinstance(entry, dict) and entry.get("name") else str(agent_uuid)
    bindings = _frozen_bindings_for_agent(entry)
    if not bindings:
        return None
    from farna.core.environment_profile_pinning import get_node_profile_binding_context

    frozen_profile = frozen_environment_profile(env_slot)
    node_ctx = get_node_profile_binding_context()
    per_node_profile = node_ctx is not None and environment_profile_id is not None and node_ctx.effective_profile_id == str(environment_profile_id)
    if environment_profile_id is not None and frozen_profile is None and not per_node_profile:
        raise LocalProviderBindingsRefusedError(
            agent_label,
            reason=(f"Runner bindings refused (fail-closed): agent '{agent_label}' carries bindings but its environment profile '{environment_profile_id}' was not frozen in the run binding snapshot; refusing binding injection."),
        )
    live_profile_override = per_node_profile and (frozen_profile is None or getattr(frozen_profile, "id", None) != environment_profile_id)
    opted_in, profile_rationale = (True, None)
    if not live_profile_override and frozen_profile is not None:
        opted_in, profile_rationale = _profile_opt_in_from_profile(frozen_profile, agent_label)
    if not opted_in:
        raise LocalProviderBindingsRefusedError(agent_label, reason=profile_rationale)
    frozen_backends = frozen_runner_binding_backends(env_slot)
    backend_ids = {binding.model_backend_id for binding in bindings}
    async with session_factory() as session, session.begin():
        await set_rls_org(session, org_uuid)
        await set_rls_execution_context(session)
        if live_profile_override:
            opted_in, profile_rationale = await _profile_opt_in_state(session, org_uuid, environment_profile_id, agent_label)
            if not opted_in:
                raise LocalProviderBindingsRefusedError(agent_label, reason=profile_rationale)
        credential_result = await session.execute(
            select(
                ModelBackend.id,
                ModelBackend.credentials_ciphertext,
                ModelBackend.status,
            ).where(
                ModelBackend.organisation_id == org_uuid,
                ModelBackend.id.in_(backend_ids),
            )
        )
        live_credential_rows: dict[uuid.UUID, tuple[bytes | None, str]] = {}
        for row in credential_result.all():
            live_credential_rows[row[0]] = (row[1], str(row[2] or ""))
        backends_by_id = _frozen_backend_rows(frozen_backends, bindings, live_credential_rows)
        settings = get_settings()
        secrets_backend = create_secrets_backend(fernet_key=settings.fernet_key, session=session)
        return await _resolve_binding_values(secrets_backend, bindings, backends_by_id)


async def resolve_agent_bindings(  # NOSONAR S3776 - one binding-resolution orchestration step; frozen and live arms are one documented contract
    *,
    session_factory: Any,
    org_id: uuid.UUID | str | None,
    agent_id: uuid.UUID | str | None,
    environment_profile_id: uuid.UUID | None = None,
    run_id: str = "",
    node_id: str = "",
    frozen_snapshot: tuple[SlotBindingSnapshot, ...] | None = None,
) -> dict[str, str]:
    """Resolve an agent's runner bindings to credential values at provision time.

    The resolved mapping is keyed by the binding's target env var and is NOT
    injected into the job container: the dispatch seals it inside the
    short-lived per-run egress broker token and the control-plane proxy injects
    it host-side. Node ``env_vars_extra`` still merges last for non-credential
    variables (the reviewbot ``GITHUB_TOKEN`` override keeps working).

    FRESH short-lived hub per provisioning (documented one-instance-per-run),
    resolving ONLY the referenced backends, explicitly disposed via the async
    context manager. Every resolved binding is audit-logged (backend id, env
    var name, run id — NEVER values).

    Raises:
        LocalProviderBindingsRefusedError: the Local provider tier refuses
            bindings without an explicit profile opt-in.
        AgentBindingResolutionError: any other provision-time failure.
    """
    org_uuid = _uuid_or_none(org_id)
    agent_uuid = _uuid_or_none(agent_id)
    if session_factory is None or org_uuid is None or agent_uuid is None:
        return {}

    resolved: dict[str, str]
    resolved_backend_by_var: dict[str, uuid.UUID]
    if frozen_snapshot is not None:
        frozen_resolution = await _resolve_frozen_agent_bindings(
            session_factory=session_factory,
            org_uuid=org_uuid,
            agent_uuid=agent_uuid,
            environment_profile_id=environment_profile_id,
            frozen_snapshot=frozen_snapshot,
        )
        if frozen_resolution is None:
            return {}
        resolved, resolved_backend_by_var = frozen_resolution
    else:
        from farna.core.secrets_backend import create_secrets_backend
        from farna.db.models.agent import Agent
        from farna.db.models.agent_runner_binding import AgentRunnerBinding
        from farna.db.rls import set_rls_execution_context, set_rls_org
        from farna.settings import get_settings

        async with session_factory() as session, session.begin():
            await set_rls_org(session, org_uuid)
            await set_rls_execution_context(session)

            bindings_rows = await session.execute(select(AgentRunnerBinding).where(AgentRunnerBinding.agent_id == agent_uuid))
            bindings = list(bindings_rows.scalars())
            if not bindings:
                return {}

            backend_ids = {binding.model_backend_id for binding in bindings}
            backends_rows = await session.execute(
                select(ModelBackend).where(
                    ModelBackend.organisation_id == org_uuid,
                    ModelBackend.id.in_(backend_ids),
                )
            )
            backends_by_id = {row.id: row for row in backends_rows.scalars()}
            inactive = [row for row in backends_by_id.values() if str(getattr(row, "status", "active") or "active") != "active"]
            if inactive:
                first_inactive = inactive[0]
                raise AgentBindingResolutionError(
                    f"bound model backend '{getattr(first_inactive, 'name', first_inactive.id)}' is not active; refusing runner binding injection",
                    backend_id=first_inactive.id,
                )

            agent_rows = await session.execute(select(Agent).where(Agent.id == agent_uuid))
            agent_row = agent_rows.scalar_one_or_none()
            agent_label = agent_row.name if agent_row is not None else str(agent_uuid)

            opted_in, profile_rationale = await _profile_opt_in_state(session, org_uuid, environment_profile_id, agent_label)
            if not opted_in:
                raise LocalProviderBindingsRefusedError(agent_label, reason=profile_rationale)

            settings = get_settings()
            secrets_backend = create_secrets_backend(fernet_key=settings.fernet_key, session=session)
            resolved, resolved_backend_by_var = await _resolve_binding_values(secrets_backend, bindings, backends_by_id)

    for target_env_var in resolved:
        _log.info(
            "sandbox_agent.binding_injected",
            extra={
                "run_id": run_id,
                "node_id": node_id,
                "target_env_var": target_env_var,
                "backend_id": str(resolved_backend_by_var[target_env_var]),
            },
        )
    return resolved


def _uuid_or_none(value: Any) -> uuid.UUID | None:
    if value is None:
        return None
    if isinstance(value, uuid.UUID):
        return value
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError):
        return None
