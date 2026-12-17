"""Composition-root binding assembly and mint gate (ARCH-04).

The composition root selects and assembles every bound installation slot. An
installation whose required execution-environment binding cannot be selected is
rejected at mint with :class:`UnboundSlotError` naming the slot and its
requirement, before any job starts.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from farna.composition_root.execution_environment import (
    build_execution_environment_adapter,
    require_execution_environment_binding,
)
from farna.composition_root.selection import (
    EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT,
    REQUIRED_INSTALLATION_SLOTS,
    select_execution_environment_provider,
)
from farna.ports import BindingDecision

if TYPE_CHECKING:
    from farna.adapters.execution_environment import RuntimeProviderAdapter
    from farna.core.runtime_provider.hub import RuntimeProviderHub


@dataclass(frozen=True)
class AssembledInstallationBindings:
    """Bindings selected, assembled and validated by the composition root for one mint."""

    execution_environment: RuntimeProviderAdapter
    execution_environment_decision: BindingDecision


def mint_installation_bindings(
    profile: Any | None,
    *,
    hub: RuntimeProviderHub | None = None,
) -> AssembledInstallationBindings:
    """Select, assemble and validate every required slot binding at mint."""
    from farna.core.runtime_provider import ProviderNotConfiguredError, build_hub

    resolved_hub = hub if hub is not None else build_hub()
    provider = select_execution_environment_provider(
        profile,
        hub=resolved_hub,
        unbound_error_types=(ProviderNotConfiguredError,),
    )
    adapter = build_execution_environment_adapter(provider)
    decision = require_execution_environment_binding(provider, adapter=adapter)
    return AssembledInstallationBindings(
        execution_environment=adapter,
        execution_environment_decision=decision,
    )


__all__ = [
    "EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT",
    "REQUIRED_INSTALLATION_SLOTS",
    "AssembledInstallationBindings",
    "mint_installation_bindings",
]
