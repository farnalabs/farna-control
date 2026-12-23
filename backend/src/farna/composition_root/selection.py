"""Composition-root binding selection for the execution-environment port (ARCH-04).

This module is the single place that selects a runtime-provider binding from a
runtime-provider hub. It imports only the port contracts (never ``farna.core``
or concrete adapters), so callers in core and connector packages can reach the
selection gate without creating a module cycle or depending on concrete
adapters; adapter assembly stays in
:mod:`farna.composition_root.installation`.
"""

from __future__ import annotations

from typing import Any

from farna.execution_environment_capabilities import (
    DEFAULT_EXECUTION_ENVIRONMENT_PROVIDER,
    EXECUTION_ENVIRONMENT_REQUIRED_CAPABILITIES,
)
from farna.ports.bindings import (
    SLOT_EXECUTION_ENVIRONMENT,
    SlotRequirement,
    UnboundSlotError,
)

EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT = SlotRequirement(
    slot=SLOT_EXECUTION_ENVIRONMENT,
    requirement=("an execution-environment binding providing required capabilities " + ", ".join(sorted(EXECUTION_ENVIRONMENT_REQUIRED_CAPABILITIES))),
)

REQUIRED_INSTALLATION_SLOTS: tuple[SlotRequirement, ...] = (EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT,)

#: ``DEFAULT_EXECUTION_ENVIRONMENT_PROVIDER`` is re-exported from the neutral
#: capability leaf (``farna.execution_environment_capabilities``) so mint and
#: selection share one source for the profile-less default provider.
__all__ = [
    "DEFAULT_EXECUTION_ENVIRONMENT_PROVIDER",
    "EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT",
    "REQUIRED_INSTALLATION_SLOTS",
    "is_runtime_provider_registered",
    "select_default_execution_environment_provider",
    "select_execution_environment_provider",
    "select_registered_execution_environment_provider",
]


def select_execution_environment_provider(
    profile: Any | None,
    *,
    hub: Any,
    unbound_error_types: tuple[type[Exception], ...],
) -> Any:
    """Select the execution-environment provider binding for *profile*.

    Selection is owned by the composition root: this is the only production
    function that calls ``RuntimeProviderHub.resolve``. A missing profile
    (``None``) resolves the default route via
    :func:`select_default_execution_environment_provider` (the hub's
    registered ``e2b`` provider — the same rule the legacy dispatch path
    applies), never an unconditional refusal. A profile with no resolvable
    provider binding, or a default route with no registered provider, fails
    closed at mint with :class:`UnboundSlotError` naming the unbound required
    slot and requirement, preserving the hub's own configuration remediation
    as the cause.

    ``unbound_error_types`` is the caller-supplied configuration-error family
    (``ProviderNotConfiguredError`` and its subclasses) so this module stays
    independent of ``farna.core``; new-family runtime errors are not caught and
    propagate unchanged.
    """
    if profile is None:
        return select_default_execution_environment_provider(hub)
    try:
        return hub.resolve(profile)
    except unbound_error_types as exc:
        raise UnboundSlotError(EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT, cause=str(exc)) from exc


def select_registered_execution_environment_provider(hub: Any, provider_name: str) -> Any | None:
    """Return a provider registered on *hub* by name, if any (legacy E2B route)."""
    return hub.get(provider_name)


def select_default_execution_environment_provider(hub: Any) -> Any:
    """Select the default-route provider for a profile-less pipeline/snapshot.

    The default route is the hub's registered ``e2b`` provider — the same
    registered-e2b lookup the legacy dispatch path performs when a profile
    declares no provider type. This function performs only the lookup on
    *hub*; building the hub and mapping a hub build failure to
    :class:`UnboundSlotError` belong to
    :func:`farna.composition_root.binding_validation.resolve_provider_hub`.
    When the ``e2b`` provider is not registered on *hub* (``build_hub``
    registers it when ``get_e2b_api_key`` resolves a key from the
    ``FARNA_CONTROL_E2B_API_KEY`` environment variable or the runtime
    configuration override) it fails closed with :class:`UnboundSlotError`
    naming the unbound required slot and requirement; it never falls back to
    another registered provider such as ``local``.
    """
    provider = select_registered_execution_environment_provider(
        hub,
        DEFAULT_EXECUTION_ENVIRONMENT_PROVIDER,
    )
    if provider is None:
        raise UnboundSlotError(
            EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT,
            cause=(f"no execution-environment binding profile is selected and the default '{DEFAULT_EXECUTION_ENVIRONMENT_PROVIDER}' execution-environment provider is not configured (set FARNA_CONTROL_E2B_API_KEY via the environment or runtime configuration)"),
        )
    return provider


def is_runtime_provider_registered(hub: Any, provider_name: str) -> bool:
    """Whether *provider_name* is registered on the runtime-provider *hub*."""
    return select_registered_execution_environment_provider(hub, provider_name) is not None
