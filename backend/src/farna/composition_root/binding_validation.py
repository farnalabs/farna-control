"""Adapter-free installation binding validation for the shared run-creation mint gate.

The composition root owns the binding decision: it resolves the installation's
execution-environment provider through
:func:`farna.composition_root.selection.select_execution_environment_provider`
and asks the core controller to judge the provider's structural capability
manifest/probe. It imports no concrete adapter, so the DB run-creation seam can
call it without making ``farna.core`` transitively import ``farna.adapters``.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from typing import Any

from farna.composition_root.selection import (
    EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT,
    select_execution_environment_provider,
)
from farna.core.controller import decide_binding
from farna.core.runtime_provider.execution_environment_capabilities import (
    build_execution_environment_manifest,
    build_execution_environment_probe,
    execution_environment_provider_identity,
)
from farna.execution_environment_capabilities import EXECUTION_ENVIRONMENT_REQUIRED_CAPABILITIES
from farna.ports import (
    BindingDecision,
    BindingRefusedError,
    UnboundSlotError,
)

SANDBOX_TEST_REQUIRED_CAPABILITIES: frozenset[str] = EXECUTION_ENVIRONMENT_REQUIRED_CAPABILITIES

CAPABILITY_BINDING_REFUSED_AUDIT_EVENT = "run.binding_capability_refused"
CAPABILITY_BINDING_REFUSAL_AUDIT_LOCK_TIMEOUT_MS = 1000


async def record_capability_binding_refusal_audit(
    *,
    org_id: uuid.UUID,
    pipeline_id: uuid.UUID,
    snapshot_id: uuid.UUID,
    trigger_type: str,
    error: BindingRefusedError,
) -> None:
    """Record the named mint-refusal audit event in its own transaction.

    The refusal unwinds (and rolls back) the caller's run-creation
    transaction, so the event is written through the background-audit helper on
    a fresh session. The append is best-effort and logged on failure: the
    typed refusal still propagates whether or not the event can be written.
    A bounded lock wait keeps a caller transaction that already holds the
    organisation's audit-chain row lock from blocking the refusal.
    """
    from farna.core.audit_logger.background import append_background_audit_event
    from farna.db.session import AsyncSessionLocal

    await append_background_audit_event(
        AsyncSessionLocal,
        org_id=org_id,
        event_type=CAPABILITY_BINDING_REFUSED_AUDIT_EVENT,
        resource_type="pipeline",
        resource_id=pipeline_id,
        actor_source="run_mint",
        payload_json={
            "pipeline_id": str(pipeline_id),
            "attempted_snapshot_id": str(snapshot_id),
            "trigger_type": trigger_type,
            "port": error.decision.port,
            "adapter_identifier": error.adapter_identity,
            "refusal_code": error.code,
            "missing_required_capabilities": list(error.decision.missing_required),
        },
        log_key="run.binding_capability_refused.audit_append_failed",
        lock_timeout_ms=CAPABILITY_BINDING_REFUSAL_AUDIT_LOCK_TIMEOUT_MS,
    )


def require_execution_environment_binding(
    provider: Any,
    *,
    required_capabilities: Iterable[str] = SANDBOX_TEST_REQUIRED_CAPABILITIES,
    optional_capabilities: Iterable[str] = (),
) -> BindingDecision:
    """Return the eligible decision or raise a named refusal error.

    The adapter-free twin of
    :func:`farna.composition_root.execution_environment.require_execution_environment_binding`:
    it derives the same structural manifest/probe view of *provider* and judges
    it through the core controller.
    """
    identity = execution_environment_provider_identity(provider)
    manifest = build_execution_environment_manifest(provider, adapter_identity=identity)
    probe = build_execution_environment_probe(provider, manifest=manifest)
    decision = decide_binding(
        manifest,
        probe,
        required_capabilities=required_capabilities,
        optional_capabilities=optional_capabilities,
    )
    if not decision.eligible:
        raise BindingRefusedError(decision, adapter_identity=identity)
    return decision


def resolve_provider_hub(hub: Any | None) -> Any:
    """Return *hub*, building a fresh one when absent; fail closed on build failure.

    A hub build failure means the installation genuinely has no
    execution-environment provider available, so it is surfaced as the same
    :class:`UnboundSlotError` naming the unbound required slot and
    requirement (with the build error as the cause), never an opaque error.
    """
    if hub is not None:
        return hub
    from farna.core.runtime_provider import build_hub

    try:
        return build_hub()
    except Exception as exc:
        raise UnboundSlotError(
            EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT,
            cause=f"execution-environment provider hub could not be built: {exc}",
        ) from exc


def validate_installation_bindings(
    profile: Any | None,
    *,
    hub: Any | None = None,
) -> BindingDecision:
    """Select and validate the installation's execution-environment binding.

    A profile-less pipeline/snapshot (``profile is None``) resolves the
    default execution-environment route through the hub's registered ``e2b``
    provider; when no default-route provider is available, or the hub cannot
    be built, the installation fails closed with
    :class:`UnboundSlotError` naming the slot and requirement.
    """
    from farna.core.runtime_provider import ProviderNotConfiguredError

    resolved_hub = resolve_provider_hub(hub)
    provider = select_execution_environment_provider(
        profile,
        hub=resolved_hub,
        unbound_error_types=(ProviderNotConfiguredError,),
    )
    return require_execution_environment_binding(provider)


async def validate_snapshot_installation_bindings(
    session: Any,
    snapshot: Any,
    *,
    hub: Any | None = None,
) -> BindingDecision:
    """Validate the frozen snapshot's bound installation slot at run-creation mint."""
    from farna.db.crud.environment_profile import get_environment_profile

    raw_profile_id = getattr(snapshot, "environment_profile_id", None)
    if raw_profile_id is None:
        return validate_installation_bindings(None, hub=hub)
    if not isinstance(raw_profile_id, uuid.UUID):
        raise UnboundSlotError(
            EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT,
            cause=f"bound environment profile id {raw_profile_id!r} is not a valid profile UUID",
        )
    profile = await get_environment_profile(session, raw_profile_id)
    if profile is None:
        raise UnboundSlotError(
            EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT,
            cause=f"bound environment profile {raw_profile_id} was not found",
        )
    return validate_installation_bindings(profile, hub=hub)


__all__ = [
    "CAPABILITY_BINDING_REFUSED_AUDIT_EVENT",
    "SANDBOX_TEST_REQUIRED_CAPABILITIES",
    "record_capability_binding_refusal_audit",
    "require_execution_environment_binding",
    "validate_installation_bindings",
    "validate_snapshot_installation_bindings",
]
