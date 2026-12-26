"""Catalogue bundle lifecycle, compatibility declarations and mint-time enforcement (AGT-04, AGT-05).

Every shipped Agents catalogue bundle version declares the named stack tuples it
is compatible with, the closed capability-manifest capabilities it needs and its
canonical content digest. A version can also carry a deprecation declaration and
the version that replaces it. At run mint the frozen binding snapshot's resolved
capabilities and the run's named stack tuple must satisfy the Agent's *pinned*
bundle version (identifier, version and digest recorded at selection): an
incompatible stack tuple or absent required capability fails closed with a named
refusal naming the bundle, the compatibility declaration or the port, capability
and adapter. A pinned historical bundle version keeps resolving after it is
deprecated or superseded, so a historical run stays bound to the version it was
minted with.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Final

from farna.catalogue_bundle_content import bundle_content_digest, get_catalogue_bundle_content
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
CATALOGUE_BUNDLE_PIN_MISMATCH_CODE: Final[str] = "catalogue_bundle.pin_mismatch"

CATALOGUE_BUNDLE_REFUSAL_PORT: Final[str] = "catalogue_bundle"
BETA_REFERENCE_STACK_TUPLE: Final[str] = "python-uv-pytest"
CATALOGUE_BUNDLE_VERSION: Final[str] = "1.0.0"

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
    """The support, compatibility and lifecycle declaration of one bundle version."""

    identifier: str
    version: str
    compatible_stack_tuples: tuple[str, ...]
    required_capabilities: tuple[CatalogueCapabilityRequirement, ...]
    content_digest: str
    deprecated: bool = False
    deprecation_notice: str | None = None
    replaced_by_version: str | None = None

    def __post_init__(self) -> None:
        if not self.identifier.strip():
            raise ValueError("catalogue bundle requirements require a non-empty identifier")
        if not self.version.strip():
            raise ValueError("catalogue bundle requirements require a non-empty version")
        if not self.compatible_stack_tuples:
            raise ValueError(f"catalogue bundle {self.identifier!r} version {self.version!r} must declare at least one compatible stack tuple")
        if any(not value.strip() for value in self.compatible_stack_tuples):
            raise ValueError(f"catalogue bundle {self.identifier!r} version {self.version!r} declares a blank compatible stack tuple")
        if self.deprecated and not (self.deprecation_notice or "").strip():
            raise ValueError(f"deprecated catalogue bundle {self.identifier!r} version {self.version!r} must carry a deprecation notice")
        if not self.deprecated and self.deprecation_notice is not None:
            raise ValueError(f"catalogue bundle {self.identifier!r} version {self.version!r} carries a deprecation notice but is not deprecated")
        if self.replaced_by_version is not None and not self.deprecated:
            raise ValueError(f"catalogue bundle {self.identifier!r} version {self.version!r} names a replacement but is not deprecated")


def _workspace_requirements() -> tuple[CatalogueCapabilityRequirement, ...]:
    return tuple(CatalogueCapabilityRequirement(port=EXECUTION_ENVIRONMENT_PORT, capability=capability) for capability in _WORKSPACE_CAPABILITIES)


def _requirement(
    identifier: str,
    *,
    compatible_stack_tuples: tuple[str, ...],
    required_capabilities: tuple[CatalogueCapabilityRequirement, ...],
    content_digest: str,
    deprecated: bool = False,
    deprecation_notice: str | None = None,
    replaced_by_version: str | None = None,
) -> CatalogueBundleRequirements:
    return CatalogueBundleRequirements(
        identifier=identifier,
        version=CATALOGUE_BUNDLE_VERSION,
        compatible_stack_tuples=compatible_stack_tuples,
        required_capabilities=required_capabilities,
        content_digest=content_digest,
        deprecated=deprecated,
        deprecation_notice=deprecation_notice,
        replaced_by_version=replaced_by_version,
    )


CATALOGUE_BUNDLE_CURRENT_VERSIONS: Mapping[str, str] = {
    "runtime-repository": CATALOGUE_BUNDLE_VERSION,
    "runtime-review-workspace": CATALOGUE_BUNDLE_VERSION,
    "persona-pull-request-reviewer": CATALOGUE_BUNDLE_VERSION,
    "persona-specification-implementer": CATALOGUE_BUNDLE_VERSION,
}

CATALOGUE_BUNDLE_REQUIREMENTS: Mapping[tuple[str, str], CatalogueBundleRequirements] = {
    ("runtime-repository", CATALOGUE_BUNDLE_VERSION): _requirement(
        "runtime-repository",
        compatible_stack_tuples=(BETA_REFERENCE_STACK_TUPLE,),
        required_capabilities=_workspace_requirements(),
        content_digest="sha256:4b0aa6b04e939de7554f83c9c844f355ba798eef899ace6926bec8fe77c54ddc",
    ),
    ("runtime-review-workspace", CATALOGUE_BUNDLE_VERSION): _requirement(
        "runtime-review-workspace",
        compatible_stack_tuples=(BETA_REFERENCE_STACK_TUPLE,),
        required_capabilities=tuple(requirement for requirement in _workspace_requirements() if requirement.capability != CAPABILITY_WORKSPACE_FILE_WRITE),
        content_digest="sha256:650855e10ca33bc7110a7f3eb836caf39d2f175fa22c2e094ae1cac4ae04b6c7",
    ),
    ("persona-pull-request-reviewer", CATALOGUE_BUNDLE_VERSION): _requirement(
        "persona-pull-request-reviewer",
        compatible_stack_tuples=(BETA_REFERENCE_STACK_TUPLE,),
        required_capabilities=(
            CatalogueCapabilityRequirement(port=EXECUTION_ENVIRONMENT_PORT, capability=CAPABILITY_WORKSPACE_EXEC),
            CatalogueCapabilityRequirement(port=EXECUTION_ENVIRONMENT_PORT, capability=CAPABILITY_WORKSPACE_FILE_READ),
            CatalogueCapabilityRequirement(port=SOURCE_HOST_PORT, capability=CAPABILITY_PULL_REQUEST_READ),
        ),
        content_digest="sha256:98784ffc9889e091cb0d5e294b42affa769790d89d015849c056d96521141d88",
    ),
    ("persona-specification-implementer", CATALOGUE_BUNDLE_VERSION): _requirement(
        "persona-specification-implementer",
        compatible_stack_tuples=(BETA_REFERENCE_STACK_TUPLE,),
        required_capabilities=_workspace_requirements(),
        content_digest="sha256:87dae91dcf92a06119eeae4c8e4b5593981a3f649afaf68b6e015baa018ec50f",
    ),
}


def current_catalogue_bundle_version(identifier: str) -> str | None:
    """Return the current selectable bundle version for one identifier."""
    return CATALOGUE_BUNDLE_CURRENT_VERSIONS.get(identifier)


def get_catalogue_bundle_requirements(identifier: str, version: str | None = None) -> CatalogueBundleRequirements | None:
    """Return the declared support contract for one catalogue bundle version.

    With ``version=None`` the current selectable version is resolved; an
    explicit version resolves that exact (possibly historical or deprecated)
    version.
    """
    resolved_version = current_catalogue_bundle_version(identifier) if version is None else version
    if resolved_version is None:
        return None
    return CATALOGUE_BUNDLE_REQUIREMENTS.get((identifier, resolved_version))


def list_catalogue_bundle_version_requirements(identifier: str) -> tuple[CatalogueBundleRequirements, ...]:
    """Return every declared version of one bundle, current version first."""
    current = current_catalogue_bundle_version(identifier)
    records = [requirements for (bundle_identifier, _version), requirements in CATALOGUE_BUNDLE_REQUIREMENTS.items() if bundle_identifier == identifier]
    records.sort(key=lambda record: (record.version == current, tuple(int(part) for part in record.version.split("."))), reverse=True)
    return tuple(records)


def catalogue_bundle_compatible_stack_names(compatible_stack_tuples: tuple[str, ...]) -> tuple[str, ...]:
    """Return the manifest display names for declared compatible stack tuples."""
    stacks_by_id = {stack.id: stack.name for stack in load_manifest().supported_stacks}
    return tuple(stacks_by_id.get(stack_tuple, stack_tuple) for stack_tuple in compatible_stack_tuples)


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
    """The run's stack tuple is outside the bundle version's compatibility declaration."""

    def __init__(self, *, bundle_identifier: str, compatible_stack_tuples: tuple[str, ...], run_stack_tuple: str) -> None:
        self.bundle_identifier = bundle_identifier
        self.compatible_stack_tuples = compatible_stack_tuples
        self.run_stack_tuple = run_stack_tuple
        supported = ", ".join(compatible_stack_tuples)
        super().__init__(
            detail=(f"Catalogue bundle '{bundle_identifier}' declares compatibility with stack tuple(s) '{supported}' but this run's stack tuple is '{run_stack_tuple}' ({CATALOGUE_BUNDLE_STACK_TUPLE_MISMATCH_CODE})."),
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
    """A catalogue-sourced Agent names a bundle or version with no declaration."""

    def __init__(self, *, bundle_identifier: str, bundle_version: str | None = None) -> None:
        self.bundle_identifier = bundle_identifier
        self.bundle_version = bundle_version
        label = bundle_identifier.strip() or "<missing>"
        version_suffix = f" version '{bundle_version}'" if bundle_version else ""
        super().__init__(
            detail=f"Catalogue bundle provenance names unknown catalogue bundle '{label}'{version_suffix}; mint refused ({CATALOGUE_BUNDLE_UNKNOWN_CODE}).",
            refusal_code=CATALOGUE_BUNDLE_UNKNOWN_CODE,
            port=CATALOGUE_BUNDLE_REFUSAL_PORT,
            adapter_identity=label,
        )


class CatalogueBundlePinMismatchError(CatalogueBundleRefusalError):
    """A pinned catalogue source names a digest other than the declared version digest."""

    def __init__(self, *, bundle_identifier: str, bundle_version: str) -> None:
        self.bundle_identifier = bundle_identifier
        self.bundle_version = bundle_version
        super().__init__(
            detail=(f"Catalogue bundle '{bundle_identifier}' version '{bundle_version}' is pinned to a digest that does not match its declared content digest; mint refused ({CATALOGUE_BUNDLE_PIN_MISMATCH_CODE})."),
            refusal_code=CATALOGUE_BUNDLE_PIN_MISMATCH_CODE,
            port=CATALOGUE_BUNDLE_REFUSAL_PORT,
            adapter_identity=bundle_identifier,
        )


@dataclass(frozen=True, slots=True)
class CatalogueSourcePin:
    """The identifier, version and digest a catalogue-sourced Agent was pinned to."""

    identifier: str
    version: str
    digest: str


@dataclass(frozen=True, slots=True)
class SlotCapabilityFacts:
    """One minted slot snapshot's adapter identity and resolved capabilities."""

    slot: str
    adapter_identifier: str
    resolved_capabilities: tuple[str, ...]


def current_run_stack_tuple() -> str:
    """Return the named stack tuple of the pinned reference stack the run mints on."""
    return load_manifest().reference_stack.stack_tuple


def resolve_catalogue_bundle_pin(identifier: str, version: str, digest: str) -> CatalogueBundleRequirements:
    """Resolve one pinned bundle version, verifying both declaration and content digests."""
    requirements = get_catalogue_bundle_requirements(identifier, version)
    if requirements is None:
        raise CatalogueBundleUnknownError(bundle_identifier=identifier, bundle_version=version)
    content = get_catalogue_bundle_content(identifier, version)
    if content is None:
        raise CatalogueBundleUnknownError(bundle_identifier=identifier, bundle_version=version)
    if requirements.content_digest != digest:
        raise CatalogueBundlePinMismatchError(bundle_identifier=identifier, bundle_version=version)
    if bundle_content_digest(content) != digest:
        raise CatalogueBundlePinMismatchError(bundle_identifier=identifier, bundle_version=version)
    return requirements


def validate_catalogue_bundle_compatibility(identifier: str, version: str, run_stack_tuple: str) -> CatalogueBundleRequirements:
    """Enforce a bundle version's compatibility declaration for one stack tuple."""
    requirements = get_catalogue_bundle_requirements(identifier, version)
    if requirements is None:
        raise CatalogueBundleUnknownError(bundle_identifier=identifier, bundle_version=version)
    if run_stack_tuple not in requirements.compatible_stack_tuples:
        raise CatalogueBundleStackMismatchError(
            bundle_identifier=identifier,
            compatible_stack_tuples=requirements.compatible_stack_tuples,
            run_stack_tuple=run_stack_tuple,
        )
    return requirements


def _catalogue_source_pin(entry: Any) -> CatalogueSourcePin | None:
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
    raw_version = source.get("version")
    version = raw_version.strip() if isinstance(raw_version, str) else ""
    if not version:
        raise CatalogueBundleUnknownError(bundle_identifier=identifier)
    raw_digest = source.get("digest")
    digest = raw_digest.strip() if isinstance(raw_digest, str) else ""
    if not digest:
        raise CatalogueBundleUnknownError(bundle_identifier=identifier, bundle_version=version)
    return CatalogueSourcePin(identifier=identifier, version=version, digest=digest)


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
    pin: CatalogueSourcePin,
    resolved_stack: str,
    slot_by_name: Mapping[str, SlotCapabilityFacts],
) -> None:
    requirements = resolve_catalogue_bundle_pin(pin.identifier, pin.version, pin.digest)
    if resolved_stack not in requirements.compatible_stack_tuples:
        raise CatalogueBundleStackMismatchError(
            bundle_identifier=pin.identifier,
            compatible_stack_tuples=requirements.compatible_stack_tuples,
            run_stack_tuple=resolved_stack,
        )
    _validate_slot_capabilities(
        bundle_identifier=pin.identifier,
        requirements=requirements,
        slot_by_name=slot_by_name,
    )


def validate_catalogue_bundle_requirements(
    snapshots: Iterable[SlotCapabilityFacts],
    conformance_agents: Iterable[Mapping[str, Any]],
    *,
    run_stack_tuple: str | None = None,
) -> None:
    """Fail closed when a catalogue-sourced Agent's pinned bundle version is unsatisfied."""
    slot_by_name = {snapshot.slot: snapshot for snapshot in snapshots}
    resolved_stack = current_run_stack_tuple() if run_stack_tuple is None else run_stack_tuple
    for entry in conformance_agents:
        pin = _catalogue_source_pin(entry)
        if pin is None:
            continue
        _validate_catalogue_entry(
            pin=pin,
            resolved_stack=resolved_stack,
            slot_by_name=slot_by_name,
        )


__all__ = [
    "BETA_REFERENCE_STACK_TUPLE",
    "CATALOGUE_BUNDLE_CURRENT_VERSIONS",
    "CATALOGUE_BUNDLE_PIN_MISMATCH_CODE",
    "CATALOGUE_BUNDLE_REQUIRED_CAPABILITY_MISSING_CODE",
    "CATALOGUE_BUNDLE_REQUIREMENTS",
    "CATALOGUE_BUNDLE_STACK_TUPLE_MISMATCH_CODE",
    "CATALOGUE_BUNDLE_UNKNOWN_CODE",
    "CATALOGUE_BUNDLE_VERSION",
    "CatalogueBundleCapabilityMissingError",
    "CatalogueBundlePinMismatchError",
    "CatalogueBundleRefusalError",
    "CatalogueBundleRequirements",
    "CatalogueBundleStackMismatchError",
    "CatalogueBundleUnknownError",
    "CatalogueCapabilityRequirement",
    "CatalogueSourcePin",
    "SlotCapabilityFacts",
    "catalogue_bundle_compatible_stack_names",
    "current_catalogue_bundle_version",
    "current_run_stack_tuple",
    "get_catalogue_bundle_requirements",
    "list_catalogue_bundle_version_requirements",
    "resolve_catalogue_bundle_pin",
    "validate_catalogue_bundle_compatibility",
    "validate_catalogue_bundle_requirements",
]
