"""Component compatibility evaluation, reporting and selection enforcement (COMP-05).

Each installed component in the generated Components inventory declares its
compatibility with every declared stack tuple and version. This module evaluates
those declarations: a compatible selection returns a decision naming the
declaration it relied on, a report explains every component's compatibility for
a selected stack and version, and an unsupported stack, version or component
declaration raises a refusal whose reason names exactly why the selection cannot
be used.
"""

from __future__ import annotations

from typing import Final, Literal

from pydantic import BaseModel, ConfigDict, model_validator

from farna.components_inventory import (
    ComponentCompatibilityRecord,
    ComponentRecord,
    ComponentsInventory,
    FieldProvenanceClass,
    StackTupleRecord,
)

STACK_NOT_DECLARED_CODE: Final[str] = "component_compatibility.stack_not_declared"
STACK_NOT_SUPPORTED_CODE: Final[str] = "component_compatibility.stack_not_supported"
DECLARATION_INCOMPATIBLE_CODE: Final[str] = "component_compatibility.declaration_incompatible"
VERSION_NOT_SUPPORTED_CODE: Final[str] = "component_compatibility.version_not_supported"
UNKNOWN_COMPONENT_CODE: Final[str] = "component_compatibility.unknown_component"

StackStatus = Literal["supported", "not_yet_supported", "planned"]
COMPONENT_COMPATIBILITY_DECISION_FIELD_PROVENANCE: Final[dict[str, FieldProvenanceClass]] = {
    "component_id": "declared",
    "component_name": "declared",
    "compatible": "derived",
    "reason": "derived",
    "code": "derived",
    "declared_versions": "declared",
    "reference": "derived",
}
COMPONENT_COMPATIBILITY_SELECTION_FIELD_PROVENANCE: Final[dict[str, FieldProvenanceClass]] = {
    "component_id": "declared",
    "component_name": "declared",
    "stack_tuple": "declared",
    "stack_name": "declared",
    "version": "declared",
    "compatible": "derived",
    "reason": "derived",
    "declared_versions": "declared",
    "reference": "derived",
}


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
    provenance: Literal["declared"] = "declared"
    field_provenance: dict[str, FieldProvenanceClass]

    @model_validator(mode="after")
    def _validate_field_provenance(self) -> ComponentCompatibilitySelection:
        if self.field_provenance != COMPONENT_COMPATIBILITY_SELECTION_FIELD_PROVENANCE:
            raise ValueError("component compatibility selection field_provenance must cover every declared field with its provenance class")
        return self


class ComponentCompatibilityDecision(BaseModel):
    """One component's compatibility verdict for a selected stack tuple and version."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    component_id: str
    component_name: str
    compatible: bool
    reason: str | None = None
    code: str | None = None
    declared_versions: tuple[str, ...] = ()
    reference: str = ""
    provenance: Literal["declared"] = "declared"
    field_provenance: dict[str, FieldProvenanceClass]

    @model_validator(mode="after")
    def _validate_field_provenance(self) -> ComponentCompatibilityDecision:
        if self.field_provenance != COMPONENT_COMPATIBILITY_DECISION_FIELD_PROVENANCE:
            raise ValueError("component compatibility decision field_provenance must cover every declared field with its provenance class")
        return self


class ComponentCompatibilityReport(BaseModel):
    """Every component's compatibility verdict for one selected stack tuple and version."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    stack_tuple: str
    stack_name: str | None = None
    stack_status: StackStatus | None = None
    version: str
    selection_allowed: bool
    components: tuple[ComponentCompatibilityDecision, ...]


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
    return next((candidate for candidate in (*inventory.supported_stack_tuples, *inventory.declared_stack_tuples) if candidate.id == stack_tuple), None)


def _find_declaration(component: ComponentRecord, stack_tuple: str) -> ComponentCompatibilityRecord | None:
    return next((candidate for candidate in component.compatibility if candidate.stack_tuple == stack_tuple), None)


def _unsupported_because_stack_undeclared(component: ComponentRecord, stack_tuple: str) -> ComponentCompatibilityDecision:
    return ComponentCompatibilityDecision(
        component_id=component.id,
        component_name=component.name,
        compatible=False,
        reason=f"The stack tuple '{stack_tuple}' is not declared in the pinned version manifest.",
        code=STACK_NOT_DECLARED_CODE,
        provenance="declared",
        field_provenance=dict(COMPONENT_COMPATIBILITY_DECISION_FIELD_PROVENANCE),
    )


def _unsupported_because_stack_not_supported(component: ComponentRecord, stack: StackTupleRecord) -> ComponentCompatibilityDecision:
    pending = (stack.pending_reason or "").strip() or "no passing end-to-end proof is recorded yet."
    return ComponentCompatibilityDecision(
        component_id=component.id,
        component_name=component.name,
        compatible=False,
        reason=f"{stack.name} ({stack.id}) is not supported yet and cannot be used: {pending}",
        code=STACK_NOT_SUPPORTED_CODE,
        provenance="declared",
        field_provenance=dict(COMPONENT_COMPATIBILITY_DECISION_FIELD_PROVENANCE),
    )


def _decision_for_declaration(component: ComponentRecord, stack: StackTupleRecord, declaration: ComponentCompatibilityRecord | None, version: str) -> ComponentCompatibilityDecision:
    if declaration is None:
        return ComponentCompatibilityDecision(
            component_id=component.id,
            component_name=component.name,
            compatible=False,
            reason=f"{component.name} does not declare compatibility with the {stack.name} ({stack.id}) stack.",
            code=DECLARATION_INCOMPATIBLE_CODE,
            provenance="declared",
            field_provenance=dict(COMPONENT_COMPATIBILITY_DECISION_FIELD_PROVENANCE),
        )
    if declaration.status != "compatible":
        declared_reason = (declaration.reason or "").strip() or "no compatibility reason is recorded."
        return ComponentCompatibilityDecision(
            component_id=component.id,
            component_name=component.name,
            compatible=False,
            reason=f"{component.name} cannot be used with {stack.name} ({stack.id}) version {version}: {declared_reason}",
            code=DECLARATION_INCOMPATIBLE_CODE,
            declared_versions=declaration.versions,
            reference=declaration.reference,
            provenance=declaration.provenance,
            field_provenance=dict(COMPONENT_COMPATIBILITY_DECISION_FIELD_PROVENANCE),
        )
    if version not in declaration.versions:
        declared = ", ".join(declaration.versions) or "none"
        return ComponentCompatibilityDecision(
            component_id=component.id,
            component_name=component.name,
            compatible=False,
            reason=f"{component.name} is not declared compatible with version {version} of {stack.name} ({stack.id}); declared compatible version(s): {declared}.",
            code=VERSION_NOT_SUPPORTED_CODE,
            declared_versions=declaration.versions,
            reference=declaration.reference,
            provenance=declaration.provenance,
            field_provenance=dict(COMPONENT_COMPATIBILITY_DECISION_FIELD_PROVENANCE),
        )
    return ComponentCompatibilityDecision(
        component_id=component.id,
        component_name=component.name,
        compatible=True,
        declared_versions=declaration.versions,
        reference=declaration.reference,
        provenance=declaration.provenance,
        field_provenance=dict(COMPONENT_COMPATIBILITY_DECISION_FIELD_PROVENANCE),
    )


def evaluate_component_compatibility(
    inventory: ComponentsInventory,
    *,
    component_id: str,
    stack_tuple: str,
    version: str,
) -> ComponentCompatibilityDecision:
    """Evaluate one component against its compatibility declaration.

    Returns the decision (compatible or refused with a named reason) and raises
    :class:`ComponentCompatibilityUnknownComponentError` when the component is
    absent from the inventory.
    """
    component = _find_component(inventory, component_id)
    requested_version = version.strip()
    stack = _find_stack(inventory, stack_tuple)
    if stack is None:
        return _unsupported_because_stack_undeclared(component, stack_tuple)
    if stack.status != "supported":
        return _unsupported_because_stack_not_supported(component, stack)
    declaration = _find_declaration(component, stack.id)
    return _decision_for_declaration(component, stack, declaration, requested_version)


def build_compatibility_report(inventory: ComponentsInventory, *, stack_tuple: str, version: str) -> ComponentCompatibilityReport:
    """Explain every component's compatibility for a selected stack tuple and version."""
    requested_version = version.strip()
    stack = _find_stack(inventory, stack_tuple)
    decisions = tuple(evaluate_component_compatibility(inventory, component_id=component.id, stack_tuple=stack_tuple, version=requested_version) for component in inventory.components)
    has_incompatible = any(not decision.compatible for decision in decisions)
    selection_allowed = bool(decisions) and not has_incompatible
    return ComponentCompatibilityReport(
        stack_tuple=stack_tuple,
        stack_name=stack.name if stack is not None else None,
        stack_status=stack.status if stack is not None else None,
        version=requested_version,
        selection_allowed=selection_allowed,
        components=decisions,
    )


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
    decision = evaluate_component_compatibility(inventory, component_id=component_id, stack_tuple=stack_tuple, version=requested_version)
    if not decision.compatible:
        stack = _find_stack(inventory, stack_tuple)
        raise ComponentCompatibilityRefusalError(
            reason=decision.reason or "The selected component cannot be used.",
            code=decision.code or DECLARATION_INCOMPATIBLE_CODE,
            component_id=component.id,
            stack_tuple=stack.id if stack is not None else stack_tuple,
            version=requested_version,
        )
    stack = _find_stack(inventory, stack_tuple)
    assert stack is not None  # evaluate returned compatible only for a declared, supported stack
    return ComponentCompatibilitySelection(
        component_id=decision.component_id,
        component_name=decision.component_name,
        stack_tuple=stack.id,
        stack_name=stack.name,
        version=requested_version,
        declared_versions=decision.declared_versions,
        reference=decision.reference,
        provenance=decision.provenance,
        field_provenance=dict(COMPONENT_COMPATIBILITY_SELECTION_FIELD_PROVENANCE),
    )


__all__ = [
    "COMPONENT_COMPATIBILITY_DECISION_FIELD_PROVENANCE",
    "COMPONENT_COMPATIBILITY_SELECTION_FIELD_PROVENANCE",
    "DECLARATION_INCOMPATIBLE_CODE",
    "STACK_NOT_DECLARED_CODE",
    "STACK_NOT_SUPPORTED_CODE",
    "UNKNOWN_COMPONENT_CODE",
    "VERSION_NOT_SUPPORTED_CODE",
    "ComponentCompatibilityDecision",
    "ComponentCompatibilityError",
    "ComponentCompatibilityRefusalError",
    "ComponentCompatibilityReport",
    "ComponentCompatibilitySelection",
    "ComponentCompatibilityUnknownComponentError",
    "build_compatibility_report",
    "evaluate_component_compatibility",
    "select_component_compatibility",
]
