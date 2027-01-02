"""Policy-floor component presence checks (FLOOR-04).

The policy decision point, the policy enforcement point and the egress
mediator are the three required policy-floor components. Removal of any one
fails closed before a run is minted or a job starts or continues, with a named
failure code and one sentence; there is no silent fallback to unguarded or
unmediated execution.

This is a dependency-free neutral leaf (the same placement pattern as
``farna.policy_bundle_pin``) so the DB run-mint gate and the core dispatch
seams can share one vocabulary without the DB layer importing ``farna.core``.
Component implementations are resolved lazily at check time from their owning
modules, so a component that is uninstalled, unimportable or removed from its
module is observed as absent and fails closed.
"""

from __future__ import annotations

import importlib
from collections.abc import Callable
from enum import StrEnum
from typing import Any, Final


class FloorComponent(StrEnum):
    """The closed vocabulary of required policy-floor components."""

    POLICY_DECISION_POINT = "policy_decision_point"
    POLICY_ENFORCEMENT_POINT = "policy_enforcement_point"
    EGRESS_MEDIATOR = "egress_mediator"


FLOOR_COMPONENTS: Final[tuple[FloorComponent, ...]] = (
    FloorComponent.POLICY_DECISION_POINT,
    FloorComponent.POLICY_ENFORCEMENT_POINT,
    FloorComponent.EGRESS_MEDIATOR,
)

FLOOR_COMPONENT_FAILURE_CODES: Final[dict[FloorComponent, str]] = {
    FloorComponent.POLICY_DECISION_POINT: "floor.policy_decision_point_absent",
    FloorComponent.POLICY_ENFORCEMENT_POINT: "floor.policy_enforcement_point_absent",
    FloorComponent.EGRESS_MEDIATOR: "floor.egress_mediator_absent",
}

FLOOR_COMPONENT_ABSENT_SENTENCES: Final[dict[FloorComponent, str]] = {
    FloorComponent.POLICY_DECISION_POINT: ("The control-plane policy decision point is absent, so the run is refused before any job starts."),
    FloorComponent.POLICY_ENFORCEMENT_POINT: ("The policy enforcement point is absent, so the run is refused before any job starts."),
    FloorComponent.EGRESS_MEDIATOR: ("The egress mediator is absent, so the run is refused rather than run without mediated egress."),
}


def _normalise(component: FloorComponent | str) -> FloorComponent:
    if isinstance(component, FloorComponent):
        return component
    return FloorComponent(component)


class FloorComponentAbsentError(RuntimeError):
    """A required policy-floor component is absent; the run fails closed."""

    def __init__(self, component: FloorComponent | str) -> None:
        resolved = _normalise(component)
        self.component = resolved
        self.error_code = FLOOR_COMPONENT_FAILURE_CODES[resolved]
        self.sentence = FLOOR_COMPONENT_ABSENT_SENTENCES[resolved]
        super().__init__(f"{self.error_code}: {self.sentence}")

    def __str__(self) -> str:
        return f"{self.error_code}: {self.sentence}"


def _import_module(module_path: str) -> Any | None:
    try:
        return importlib.import_module(module_path)
    except ImportError:
        return None


def _resolve_symbol(module_path: str, attribute: str) -> Any | None:
    module = _import_module(module_path)
    if module is None:
        return None
    component = getattr(module, attribute, None)
    if not callable(component):
        return None
    return component


def _resolve_policy_decision_point() -> Any | None:
    """Resolve the control-plane policy decision point component, or ``None``."""
    return _resolve_symbol("farna.core.policy_decision.point", "PolicyDecisionPoint")


def _resolve_policy_enforcement_point() -> Any | None:
    """Resolve the policy enforcement point component, or ``None``."""
    return _resolve_symbol("farna.core.policy_enforcement.point", "PolicyEnforcementPoint")


def _resolve_egress_mediator() -> Any | None:
    """Resolve the egress mediator component (the control-plane broker), or ``None``."""
    factory = _resolve_symbol("farna.core.egress_broker", "default_egress_broker")
    if factory is None:
        return None
    broker = factory()
    if broker is None:
        return None
    if not callable(getattr(broker, "mint_token", None)):
        return None
    return broker


_COMPONENT_RESOLVERS: Final[dict[FloorComponent, Callable[[], Any | None]]] = {
    FloorComponent.POLICY_DECISION_POINT: _resolve_policy_decision_point,
    FloorComponent.POLICY_ENFORCEMENT_POINT: _resolve_policy_enforcement_point,
    FloorComponent.EGRESS_MEDIATOR: _resolve_egress_mediator,
}


def floor_component_present(component: FloorComponent | str) -> bool:
    """Return True when the named floor component resolves to its implementation."""
    resolved = _normalise(component)
    return _COMPONENT_RESOLVERS[resolved]() is not None


def require_floor_component(component: FloorComponent | str) -> None:
    """Raise :class:`FloorComponentAbsentError` when the named component is absent."""
    resolved = _normalise(component)
    if not floor_component_present(resolved):
        raise FloorComponentAbsentError(resolved)


def require_floor_components() -> None:
    """Raise :class:`FloorComponentAbsentError` for the first absent required component."""
    for component in FLOOR_COMPONENTS:
        require_floor_component(component)


__all__ = [
    "FLOOR_COMPONENTS",
    "FLOOR_COMPONENT_ABSENT_SENTENCES",
    "FLOOR_COMPONENT_FAILURE_CODES",
    "FloorComponent",
    "FloorComponentAbsentError",
    "floor_component_present",
    "require_floor_component",
    "require_floor_components",
]
