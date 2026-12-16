"""Composition-root binding selection, assembly and mint gate (ARCH-04)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import cast

from farna.adapters.execution_environment import RuntimeProviderAdapter
from farna.composition_root.execution_environment import (
    SANDBOX_TEST_REQUIRED_CAPABILITIES,
    build_execution_environment_adapter,
)
from farna.core.controller import decide_binding
from farna.core.runtime_provider import RuntimeProvider
from farna.ports import BindingDecision, BindingRefusedError
from farna.ports.bindings import (
    SLOT_EXECUTION_ENVIRONMENT,
    SlotRequirement,
    UnboundSlotError,
)

EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT = SlotRequirement(
    slot=SLOT_EXECUTION_ENVIRONMENT,
    requirement=("an execution-environment binding providing required capabilities " + ", ".join(sorted(SANDBOX_TEST_REQUIRED_CAPABILITIES))),
)

REQUIRED_INSTALLATION_SLOTS: tuple[SlotRequirement, ...] = (EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT,)


@dataclass(frozen=True)
class InstallationBindingSelection:
    """The installation's selected binding per slot, supplied to the composition root at mint."""

    execution_environment: RuntimeProvider | None = None


@dataclass(frozen=True)
class AssembledInstallationBindings:
    """Bindings selected, assembled and validated by the composition root for one mint."""

    execution_environment: RuntimeProviderAdapter
    execution_environment_decision: BindingDecision


def mint_installation_bindings(
    selection: InstallationBindingSelection | None = None,
) -> AssembledInstallationBindings:
    """Reject unbound required slots, then select and assemble every slot binding at mint."""
    selected = _selected_slot_bindings(selection)
    _require_required_slots_bound(selected)
    provider = cast("RuntimeProvider", selected[SLOT_EXECUTION_ENVIRONMENT])
    adapter = build_execution_environment_adapter(provider)
    decision = decide_binding(
        adapter.manifest(),
        adapter.probe(),
        required_capabilities=SANDBOX_TEST_REQUIRED_CAPABILITIES,
    )
    if not decision.eligible:
        raise BindingRefusedError(decision, adapter_identity=adapter.adapter_identity)
    return AssembledInstallationBindings(
        execution_environment=adapter,
        execution_environment_decision=decision,
    )


def _selected_slot_bindings(
    selection: InstallationBindingSelection | None,
) -> Mapping[str, RuntimeProvider | None]:
    chosen = selection if selection is not None else InstallationBindingSelection()
    return {SLOT_EXECUTION_ENVIRONMENT: chosen.execution_environment}


def _require_required_slots_bound(selected: Mapping[str, RuntimeProvider | None]) -> None:
    for requirement in REQUIRED_INSTALLATION_SLOTS:
        if selected.get(requirement.slot) is None:
            raise UnboundSlotError(requirement)
