"""Composition-root binding selection for the execution-environment port (ARCH-04).

This module is the single place that selects a runtime-provider binding from a
runtime-provider hub. It imports only the port contracts (never ``farna.core``
or concrete adapters), so callers in core and connector packages can reach the
selection gate without creating a module cycle or depending on concrete
adapters; adapter assembly stays in
:mod:`farna.composition_root.installation`.
"""

from __future__ import annotations

from typing import Any, Protocol

from farna.ports.bindings import (
    SLOT_EXECUTION_ENVIRONMENT,
    SlotRequirement,
    UnboundSlotError,
)
from farna.ports.execution_environment import (
    CAPABILITY_WORKSPACE_CREATE,
    CAPABILITY_WORKSPACE_EXEC,
    CAPABILITY_WORKSPACE_TEARDOWN,
)

EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT = SlotRequirement(
    slot=SLOT_EXECUTION_ENVIRONMENT,
    requirement=("an execution-environment binding providing required capabilities " + ", ".join(sorted({CAPABILITY_WORKSPACE_CREATE, CAPABILITY_WORKSPACE_EXEC, CAPABILITY_WORKSPACE_TEARDOWN}))),
)

REQUIRED_INSTALLATION_SLOTS: tuple[SlotRequirement, ...] = (EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT,)


class RuntimeProviderHubLike(Protocol):
    """The hub operations the composition root needs to select a provider binding."""

    def resolve(self, profile: Any) -> Any: ...

    def get(self, name: str) -> Any: ...


def select_execution_environment_provider(
    profile: Any | None,
    *,
    hub: RuntimeProviderHubLike,
    unbound_error_types: tuple[type[Exception], ...],
) -> Any:
    """Select the execution-environment provider binding for *profile*.

    Selection is owned by the composition root: this is the only production
    function that calls ``RuntimeProviderHub.resolve``. A profile with no
    resolvable provider binding fails closed at mint with
    :class:`UnboundSlotError` naming the unbound required slot and requirement,
    preserving the hub's own configuration remediation as the cause.

    ``unbound_error_types`` is the caller-supplied configuration-error family
    (``ProviderNotConfiguredError`` and its subclasses) so this module stays
    independent of ``farna.core``; new-family runtime errors are not caught and
    propagate unchanged.
    """
    if profile is None:
        raise UnboundSlotError(
            EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT,
            cause="no execution-environment binding profile is selected",
        )
    try:
        return hub.resolve(profile)
    except unbound_error_types as exc:
        raise UnboundSlotError(EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT, cause=str(exc)) from exc


def select_registered_execution_environment_provider(hub: RuntimeProviderHubLike, provider_name: str) -> Any | None:
    """Return a provider registered on *hub* by name, if any (legacy E2B route)."""
    return hub.get(provider_name)


def is_runtime_provider_registered(hub: RuntimeProviderHubLike, provider_name: str) -> bool:
    """Whether *provider_name* is registered on the runtime-provider *hub*."""
    return select_registered_execution_environment_provider(hub, provider_name) is not None
