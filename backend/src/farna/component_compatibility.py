"""Component compatibility selection and named refusal (COMP-05).

Each installed component in the generated Components inventory declares its
compatibility with every declared stack tuple and version. This module enforces
those declarations at selection: a compatible selection returns a decision naming
the declaration it relied on, while an unsupported stack, version or component
raises a refusal whose reason names exactly why the selection cannot be used.
"""

from __future__ import annotations

from typing import Final, Literal

from pydantic import BaseModel, ConfigDict

from farna.components_inventory import (
    ComponentCompatibilityRecord,
    ComponentRecord,
    ComponentsInventory,
    StackTupleRecord,
)

STACK_NOT_DECLARED_CODE: Final[str] = "component_compatibility.stack_not_declared"
STACK_NOT_SUPPORTED_CODE: Final[str] = "component_compatibility.stack_not_supported"
DECLARATION_INCOMPATIBLE_CODE: Final[str] = "component_compatibility.declaration_incompatible"
VERSION_NOT_SUPPORTED_CODE: Final[str] = "component_compatibility.version_not_supported"
UNKNOWN_COMPONENT_CODE: Final[str] = "component_compatibility.unknown_component"


class ComponentCompatibilitySelection(BaseModel):
    """The compatible selection decision returned for one component, stack and version."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    component_id: str
    component_name: str
    stack_tuple: str
    stack_name: str
    version: str
    compatible: Literal[True] = True
    reason: None = None
    declared_versions: tuple[str, ...]
    reference: str


class ComponentCompatibilityError(ValueError):
    """A component selection cannot be evaluated or is refused."""

    code: str = "component_compatibility.refused"

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class ComponentCompatibilityUnknownComponentError(ComponentCompatibilityError):
    """The selection names a component that is not in the generated inventory."""

    code = UNKNOWN_COMPONENT_CODE


class ComponentCompatibilityRefusalError(ComponentCompatibilityError):
    """The selected stack, version or component declaration is unsupported."""

    def __init__(
        self,
        *,
        reason: str,
        code: str,
        component_id: str,
        stack_tuple: str,
        version: str,
    ) -> None:
        super().__init__(reason)
        self.code = code
        self.component_id = component_id
        self.stack_tuple = stack_tuple
        self.version = version


def _find_component(inventory: ComponentsInventory, component_id: str) -> ComponentRecord:
    component = next((candidate for candidate in inventory.components if candidate.id == component_id), None)
    if component is None:
        declared = ", ".join(candidate.id for candidate in inventory.components)
        raise ComponentCompatibilityUnknownComponentError(
            f"Unknown component '{component_id}'; the Components inventory declares: {declared}.",
        )
    return component


def _find_stack(inventory: ComponentsInventory, stack_tuple: str) -> StackTupleRecord | None:
    return next(
        (candidate for candidate in (*inventory.supported_stack_tuples, *inventory.declared_stack_tuples) if candidate.id == stack_tuple),
        None,
    )


def _find_declaration(component: ComponentRecord, stack_tuple: str) -> ComponentCompatibilityRecord | None:
    return next((candidate for candidate in component.compatibility if candidate.stack_tuple == stack_tuple), None)


def select_component_compatibility(
    inventory: ComponentsInventory,
    *,
    component_id: str,
    stack_tuple: str,
    version: str,
) -> ComponentCompatibilitySelection:
    """Enforce the component's declaration for a stack tuple and version.

    Raises :class:`ComponentCompatibilityUnknownComponentError` when the
    component is absent and :class:`ComponentCompatibilityRefusalError` with a
    named reason when the stack, declaration or version cannot be used.
    """
    component = _find_component(inventory, component_id)
    requested_version = version.strip()
    stack = _find_stack(inventory, stack_tuple)
    if stack is None:
        raise ComponentCompatibilityRefusalError(
            reason=f"The stack tuple '{stack_tuple}' is not declared in the pinned version manifest.",
            code=STACK_NOT_DECLARED_CODE,
            component_id=component.id,
            stack_tuple=stack_tuple,
            version=requested_version,
        )
    if stack.status != "supported":
        pending = (stack.pending_reason or "").strip() or "no passing end-to-end proof is recorded yet."
        raise ComponentCompatibilityRefusalError(
            reason=f"{stack.name} ({stack.id}) is not supported yet and cannot be used: {pending}",
            code=STACK_NOT_SUPPORTED_CODE,
            component_id=component.id,
            stack_tuple=stack.id,
            version=requested_version,
        )
    declaration = _find_declaration(component, stack.id)
    if declaration is None:
        raise ComponentCompatibilityRefusalError(
            reason=f"{component.name} does not declare compatibility with the {stack.name} ({stack.id}) stack.",
            code=DECLARATION_INCOMPATIBLE_CODE,
            component_id=component.id,
            stack_tuple=stack.id,
            version=requested_version,
        )
    if declaration.status != "compatible":
        declared_reason = (declaration.reason or "").strip() or "no compatibility reason is recorded."
        raise ComponentCompatibilityRefusalError(
            reason=f"{component.name} cannot be used with {stack.name} ({stack.id}) version {requested_version}: {declared_reason}",
            code=DECLARATION_INCOMPATIBLE_CODE,
            component_id=component.id,
            stack_tuple=stack.id,
            version=requested_version,
        )
    if requested_version not in declaration.versions:
        declared = ", ".join(declaration.versions) or "none"
        raise ComponentCompatibilityRefusalError(
            reason=f"{component.name} is not declared compatible with version {requested_version} of {stack.name} ({stack.id}); declared compatible version(s): {declared}.",
            code=VERSION_NOT_SUPPORTED_CODE,
            component_id=component.id,
            stack_tuple=stack.id,
            version=requested_version,
        )
    return ComponentCompatibilitySelection(
        component_id=component.id,
        component_name=component.name,
        stack_tuple=stack.id,
        stack_name=stack.name,
        version=requested_version,
        declared_versions=declaration.versions,
        reference=declaration.reference,
    )


__all__ = [
    "DECLARATION_INCOMPATIBLE_CODE",
    "STACK_NOT_DECLARED_CODE",
    "STACK_NOT_SUPPORTED_CODE",
    "UNKNOWN_COMPONENT_CODE",
    "VERSION_NOT_SUPPORTED_CODE",
    "ComponentCompatibilityError",
    "ComponentCompatibilityRefusalError",
    "ComponentCompatibilitySelection",
    "ComponentCompatibilityUnknownComponentError",
    "select_component_compatibility",
]
