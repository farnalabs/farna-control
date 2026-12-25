"""Catalogue bundle support contract declarations and mint-time enforcement (AGT-04).

Every shipped Agents catalogue bundle declares the named stack tuple it
targets and the closed capability-manifest capabilities it needs. At run mint
the frozen binding snapshot's resolved capabilities and the run's named stack
tuple must satisfy every catalogue-sourced Agent in the run graph; an
incompatible stack tuple or absent required capability fails closed with a
named refusal naming the bundle, the tuple requirement or the port, capability
and adapter.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Final

from farna.ports import BindingDecision, BindingRefusedError
from farna.ports.execution_environment import (
    CAPABILITY_WORKSPACE_CREATE,
    CAPABILITY_WORKSPACE_EXEC,
    CAPABILITY_WORKSPACE_FILE_READ,
    CAPABILITY_WORKSPACE_FILE_WRITE,
    CAPABILITY_WORKSPACE_TEARDOWN,
)
from farna.ports.source_host import CAPABILITY_PULL_REQUEST_READ
from farna.version_manifest import load_manifest

CATALOGUE_BUNDLE_STACK_TUPLE_MISMATCH_CODE: Final[str] = "catalogue_bundle.stack_tuple_mismatch"
CATALOGUE_BUNDLE_REQUIRED_CAPABILITY_MISSING_CODE: Final[str] = "catalogue_bundle.required_capability_missing"
CATALOGUE_BUNDLE_UNKNOWN_CODE: Final[str] = "catalogue_bundle.unknown_bundle"

CATALOGUE_BUNDLE_REFUSAL_PORT: Final[str] = "catalogue_bundle"
BETA_REFERENCE_STACK_TUPLE: Final[str] = "python-uv-pytest"

EXECUTION_ENVIRONMENT_PORT: Final[str] = "execution_environment"
SOURCE_HOST_PORT: Final[str] = "source_host"

_WORKSPACE_CAPABILITIES: Final[tuple[str, ...]] = (
    CAPABILITY_WORKSPACE_CREATE,
    CAPABILITY_WORKSPACE_EXEC,
    CAPABILITY_WORKSPACE_FILE_READ,
    CAPABILITY_WORKSPACE_FILE_WRITE,
    CAPABILITY_WORKSPACE_TEARDOWN,
)


@dataclass(frozen=True, slots=True)
class CatalogueCapabilityRequirement:
    """One closed capability a catalogue bundle needs from a port."""

    port: str
    capability: str


@dataclass(frozen=True, slots=True)
class CatalogueBundleRequirements:
    """The support contract one shipped catalogue bundle declares."""

    identifier: str
    target_stack_tuple: str
    required_capabilities: tuple[CatalogueCapabilityRequirement, ...]


def _workspace_requirements() -> tuple[CatalogueCapabilityRequirement, ...]:
    return tuple(CatalogueCapabilityRequirement(port=EXECUTION_ENVIRONMENT_PORT, capability=capability) for capability in _WORKSPACE_CAPABILITIES)


CATALOGUE_BUNDLE_REQUIREMENTS: Final[Mapping[str, CatalogueBundleRequirements]] = {
    "runtime-repository": CatalogueBundleRequirements(
        identifier="runtime-repository",
        target_stack_tuple=BETA_REFERENCE_STACK_TUPLE,
        required_capabilities=_workspace_requirements(),
    ),
    "runtime-review-workspace": CatalogueBundleRequirements(
        identifier="runtime-review-workspace",
        target_stack_tuple=BETA_REFERENCE_STACK_TUPLE,
        required_capabilities=tuple(requirement for requirement in _workspace_requirements() if requirement.capability != CAPABILITY_WORKSPACE_FILE_WRITE),
    ),
    "persona-pull-request-reviewer": CatalogueBundleRequirements(
        identifier="persona-pull-request-reviewer",
        target_stack_tuple=BETA_REFERENCE_STACK_TUPLE,
        required_capabilities=(
            CatalogueCapabilityRequirement(port=EXECUTION_ENVIRONMENT_PORT, capability=CAPABILITY_WORKSPACE_EXEC),
            CatalogueCapabilityRequirement(port=EXECUTION_ENVIRONMENT_PORT, capability=CAPABILITY_WORKSPACE_FILE_READ),
            CatalogueCapabilityRequirement(port=SOURCE_HOST_PORT, capability=CAPABILITY_PULL_REQUEST_READ),
        ),
    ),
    "persona-specification-implementer": CatalogueBundleRequirements(
        identifier="persona-specification-implementer",
        target_stack_tuple=BETA_REFERENCE_STACK_TUPLE,
        required_capabilities=_workspace_requirements(),
    ),
}


def get_catalogue_bundle_requirements(identifier: str) -> CatalogueBundleRequirements | None:
    """Return the declared support contract for one catalogue bundle identifier."""
    return CATALOGUE_BUNDLE_REQUIREMENTS.get(identifier)


class CatalogueBundleRefusalError(BindingRefusedError):
    """Named fail-closed refusal for an unsatisfied catalogue bundle support contract."""

    def __init__(
        self,
        *,
        detail: str,
        refusal_code: str,
        port: str,
        adapter_identity: str,
        missing_required: tuple[str, ...] = (),
    ) -> None:
        decision = BindingDecision(
            port=port,
            eligible=False,
            refusal_code=refusal_code,
            missing_required=missing_required,
            capability_deltas=(),
            available_capabilities=frozenset(),
        )
        super().__init__(decision, adapter_identity=adapter_identity)
        self.detail = detail
        self.error_code = refusal_code


class CatalogueBundleStackMismatchError(CatalogueBundleRefusalError):
    """The run's stack tuple does not satisfy the bundle's target stack tuple."""

    def __init__(self, *, bundle_identifier: str, required_stack_tuple: str, run_stack_tuple: str) -> None:
        self.bundle_identifier = bundle_identifier
        self.required_stack_tuple = required_stack_tuple
        self.run_stack_tuple = run_stack_tuple
        super().__init__(
            detail=(f"Catalogue bundle '{bundle_identifier}' targets stack tuple '{required_stack_tuple}' but this run's stack tuple is '{run_stack_tuple}' ({CATALOGUE_BUNDLE_STACK_TUPLE_MISMATCH_CODE})."),
            refusal_code=CATALOGUE_BUNDLE_STACK_TUPLE_MISMATCH_CODE,
            port=CATALOGUE_BUNDLE_REFUSAL_PORT,
            adapter_identity=bundle_identifier,
        )


class CatalogueBundleCapabilityMissingError(CatalogueBundleRefusalError):
    """A required capability is absent from the run's bound port adapter."""

    def __init__(
        self,
        *,
        bundle_identifier: str,
        port: str,
        capability: str,
        adapter_identifier: str,
    ) -> None:
        self.bundle_identifier = bundle_identifier
        self.requirement_port = port
        self.capability = capability
        self.adapter_identifier = adapter_identifier
        super().__init__(
            detail=(f"Catalogue bundle '{bundle_identifier}' requires capability '{self.capability}' on port '{self.requirement_port}' from adapter '{self.adapter_identifier}', which the minted run does not provide ({CATALOGUE_BUNDLE_REQUIRED_CAPABILITY_MISSING_CODE})."),
            refusal_code=CATALOGUE_BUNDLE_REQUIRED_CAPABILITY_MISSING_CODE,
            port=port,
            adapter_identity=adapter_identifier,
            missing_required=(capability,),
        )


class CatalogueBundleUnknownError(CatalogueBundleRefusalError):
    """A catalogue-sourced Agent names a bundle with no declared support contract."""

    def __init__(self, *, bundle_identifier: str) -> None:
        self.bundle_identifier = bundle_identifier
        label = bundle_identifier.strip() or "<missing>"
        super().__init__(
            detail=f"Catalogue bundle provenance names unknown catalogue bundle '{label}'; mint refused ({CATALOGUE_BUNDLE_UNKNOWN_CODE}).",
            refusal_code=CATALOGUE_BUNDLE_UNKNOWN_CODE,
            port=CATALOGUE_BUNDLE_REFUSAL_PORT,
            adapter_identity=label,
        )


@dataclass(frozen=True, slots=True)
class SlotCapabilityFacts:
    """One minted slot snapshot's adapter identity and resolved capabilities."""

    slot: str
    adapter_identifier: str
    resolved_capabilities: tuple[str, ...]


def current_run_stack_tuple() -> str:
    """Return the named stack tuple of the pinned reference stack the run mints on."""
    return load_manifest().reference_stack.stack_tuple


def _catalogue_source_identifier(entry: Any) -> str | None:
    if not isinstance(entry, Mapping):
        return None
    source = entry.get("catalogue_source")
    if source is None:
        return None
    if not isinstance(source, Mapping):
        raise CatalogueBundleUnknownError(bundle_identifier="")
    raw_identifier = source.get("identifier")
    identifier = raw_identifier.strip() if isinstance(raw_identifier, str) else ""
    if not identifier:
        raise CatalogueBundleUnknownError(bundle_identifier="")
    return identifier


def _validate_slot_capabilities(
    *,
    bundle_identifier: str,
    requirements: CatalogueBundleRequirements,
    slot_by_name: Mapping[str, SlotCapabilityFacts],
) -> None:
    for requirement in requirements.required_capabilities:
        slot = slot_by_name.get(requirement.port)
        capabilities = slot.resolved_capabilities if slot is not None else ()
        if requirement.capability in capabilities:
            continue
        adapter = slot.adapter_identifier if slot is not None else f"unbound:{requirement.port}"
        raise CatalogueBundleCapabilityMissingError(
            bundle_identifier=bundle_identifier,
            port=requirement.port,
            capability=requirement.capability,
            adapter_identifier=adapter,
        )


def _validate_catalogue_entry(
    *,
    bundle_identifier: str,
    resolved_stack: str,
    slot_by_name: Mapping[str, SlotCapabilityFacts],
) -> None:
    requirements = get_catalogue_bundle_requirements(bundle_identifier)
    if requirements is None:
        raise CatalogueBundleUnknownError(bundle_identifier=bundle_identifier)
    if requirements.target_stack_tuple != resolved_stack:
        raise CatalogueBundleStackMismatchError(
            bundle_identifier=bundle_identifier,
            required_stack_tuple=requirements.target_stack_tuple,
            run_stack_tuple=resolved_stack,
        )
    _validate_slot_capabilities(
        bundle_identifier=bundle_identifier,
        requirements=requirements,
        slot_by_name=slot_by_name,
    )


def validate_catalogue_bundle_requirements(
    snapshots: Iterable[SlotCapabilityFacts],
    conformance_agents: Iterable[Mapping[str, Any]],
    *,
    run_stack_tuple: str | None = None,
) -> None:
    """Fail closed when a catalogue-sourced Agent's bundle support contract is unsatisfied."""
    slot_by_name = {snapshot.slot: snapshot for snapshot in snapshots}
    resolved_stack = current_run_stack_tuple() if run_stack_tuple is None else run_stack_tuple
    for entry in conformance_agents:
        identifier = _catalogue_source_identifier(entry)
        if identifier is None:
            continue
        _validate_catalogue_entry(
            bundle_identifier=identifier,
            resolved_stack=resolved_stack,
            slot_by_name=slot_by_name,
        )


__all__ = [
    "BETA_REFERENCE_STACK_TUPLE",
    "CATALOGUE_BUNDLE_REQUIRED_CAPABILITY_MISSING_CODE",
    "CATALOGUE_BUNDLE_REQUIREMENTS",
    "CATALOGUE_BUNDLE_STACK_TUPLE_MISMATCH_CODE",
    "CATALOGUE_BUNDLE_UNKNOWN_CODE",
    "CatalogueBundleCapabilityMissingError",
    "CatalogueBundleRefusalError",
    "CatalogueBundleRequirements",
    "CatalogueBundleStackMismatchError",
    "CatalogueBundleUnknownError",
    "CatalogueCapabilityRequirement",
    "SlotCapabilityFacts",
    "current_run_stack_tuple",
    "get_catalogue_bundle_requirements",
    "validate_catalogue_bundle_requirements",
]
