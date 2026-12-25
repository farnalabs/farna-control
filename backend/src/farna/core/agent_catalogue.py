from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any, Final

from sqlalchemy.ext.asyncio import AsyncSession

from farna.catalogue_bundle_content import (
    BUNDLE_KIND_PERSONA,
    BUNDLE_KIND_RUNTIME,
    CATALOGUE_BUNDLE_CONTENT_VERSIONS,
    AgentCatalogueBundleContent,
    BundleKind,
    content_digest,
    get_catalogue_bundle_content,
    normalised_content,
)
from farna.catalogue_bundle_requirements import (
    CATALOGUE_BUNDLE_VERSION,
    CatalogueBundlePinMismatchError,
    CatalogueBundleRequirements,
    CatalogueBundleUnknownError,
    CatalogueCapabilityRequirement,
    catalogue_bundle_compatible_stack_names,
    current_catalogue_bundle_version,
    get_catalogue_bundle_requirements,
    list_catalogue_bundle_version_requirements,
    resolve_catalogue_bundle_pin,
)
from farna.db.crud.agent import create_agent
from farna.db.models.agent import Agent
from farna.provenance_classes import ProvenanceClass

CATALOGUE_BUNDLE_VERSION_DEFAULT: Final[str] = CATALOGUE_BUNDLE_VERSION
SOURCE_PROVENANCE_CLASS: Final[str] = ProvenanceClass.OBSERVED.value


@dataclass(frozen=True, slots=True)
class AgentCatalogueBundle:
    """One immutable prebuilt bundle version listed by the Agents catalogue."""

    identifier: str
    name: str
    kind: BundleKind
    version: str
    description: str
    prompt_template: str
    agent_commands: tuple[str, ...] = ()
    required_environment_capabilities: tuple[str, ...] = ()
    connector_type_refs: tuple[dict[str, Any], ...] = ()
    compatible_stack_tuples: tuple[str, ...] = ()
    required_capabilities: tuple[CatalogueCapabilityRequirement, ...] = ()
    deprecated: bool = False
    deprecation_notice: str | None = None
    replaced_by_version: str | None = None


_BUNDLE_DISPLAY_ORDER: Final[tuple[str, ...]] = (
    "runtime-repository",
    "runtime-review-workspace",
    "persona-pull-request-reviewer",
    "persona-specification-implementer",
)


def _bundle_from_records(content: AgentCatalogueBundleContent, requirements: CatalogueBundleRequirements) -> AgentCatalogueBundle:
    return AgentCatalogueBundle(
        identifier=content.identifier,
        name=content.name,
        kind=content.kind,
        version=requirements.version,
        description=content.description,
        prompt_template=content.prompt_template,
        agent_commands=content.agent_commands,
        required_environment_capabilities=content.required_environment_capabilities,
        connector_type_refs=content.connector_type_refs,
        compatible_stack_tuples=requirements.compatible_stack_tuples,
        required_capabilities=requirements.required_capabilities,
        deprecated=requirements.deprecated,
        deprecation_notice=requirements.deprecation_notice,
        replaced_by_version=requirements.replaced_by_version,
    )


def _build_bundle(identifier: str, version: str) -> AgentCatalogueBundle | None:
    content = get_catalogue_bundle_content(identifier, version)
    requirements = get_catalogue_bundle_requirements(identifier, version)
    if content is None or requirements is None:
        return None
    return _bundle_from_records(content, requirements)


def list_agent_catalogue_bundles() -> tuple[AgentCatalogueBundle, ...]:
    """Return every shipped Agents catalogue bundle's current version in display order."""
    bundles: list[AgentCatalogueBundle] = []
    for identifier in _BUNDLE_DISPLAY_ORDER:
        version = current_catalogue_bundle_version(identifier)
        if version is None:
            continue
        bundle = _build_bundle(identifier, version)
        if bundle is None:
            raise ValueError(f"Catalogue bundle '{identifier}' declares current version '{version}' without a complete content and lifecycle declaration")
        bundles.append(bundle)
    return tuple(bundles)


def list_agent_catalogue_bundle_versions(identifier: str) -> tuple[AgentCatalogueBundle, ...]:
    """Return every declared version of one bundle, current version first."""
    bundles: list[AgentCatalogueBundle] = []
    for requirements in list_catalogue_bundle_version_requirements(identifier):
        content = get_catalogue_bundle_content(identifier, requirements.version)
        if content is None:
            raise ValueError(f"Catalogue bundle '{identifier}' version '{requirements.version}' has a lifecycle declaration without content")
        bundles.append(_bundle_from_records(content, requirements))
    return tuple(bundles)


def get_agent_catalogue_bundle(identifier: str, version: str | None = None) -> AgentCatalogueBundle | None:
    """Return one bundle version (current when omitted), or ``None`` when unknown."""
    resolved_version = current_catalogue_bundle_version(identifier) if version is None else version
    if resolved_version is None:
        return None
    return _build_bundle(identifier, resolved_version)


def resolve_pinned_agent_catalogue_bundle(identifier: str, version: str, digest: str) -> AgentCatalogueBundle:
    """Resolve a pinned bundle version after deprecation, verifying its declared digest."""
    requirements = resolve_catalogue_bundle_pin(identifier, version, digest)
    bundle = get_agent_catalogue_bundle(identifier, version)
    if bundle is None:
        raise CatalogueBundleUnknownError(bundle_identifier=identifier, bundle_version=version)
    if bundle_digest(bundle) != requirements.content_digest:
        raise CatalogueBundlePinMismatchError(bundle_identifier=identifier, bundle_version=version)
    return bundle


def bundle_content(bundle: AgentCatalogueBundle) -> dict[str, Any]:
    """Return the canonical Agent configuration a bundle materialises."""
    return normalised_content(
        name=bundle.name,
        description=bundle.description,
        is_executable=True,
        prompt_template=bundle.prompt_template,
        model_backend_id=None,
        input_schema_id=None,
        input_schema_version=None,
        output_schema_id=None,
        output_schema_version=None,
        template_id=None,
        parameter_schema_id=None,
        schema_profile=None,
        agent_commands=bundle.agent_commands,
        required_environment_capabilities=bundle.required_environment_capabilities,
        connector_type_refs=bundle.connector_type_refs,
        checks=None,
        retry_policy={},
        token_budget=None,
        max_input_length=None,
        prompt_always_visible=False,
    )


def bundle_digest(bundle: AgentCatalogueBundle) -> str:
    """Return the source content digest recorded when the bundle is copied."""
    return content_digest(bundle_content(bundle))


def catalogue_source_payload(bundle: AgentCatalogueBundle) -> dict[str, Any]:
    """Return the immutable "based on" provenance payload stored on a copy."""
    return {
        "identifier": bundle.identifier,
        "version": bundle.version,
        "digest": bundle_digest(bundle),
        "provenance_class": SOURCE_PROVENANCE_CLASS,
    }


def _version_payload(bundle: AgentCatalogueBundle) -> dict[str, Any]:
    content = bundle_content(bundle)
    return {
        "version": bundle.version,
        "digest": bundle_digest(bundle),
        "description": content["description"],
        "required_environment_capabilities": content["required_environment_capabilities"],
        "compatible_stack_tuples": list(bundle.compatible_stack_tuples),
        "compatible_stack_names": list(catalogue_bundle_compatible_stack_names(bundle.compatible_stack_tuples)),
        "deprecated": bundle.deprecated,
        "deprecation_notice": bundle.deprecation_notice,
        "replaced_by_version": bundle.replaced_by_version,
    }


def agent_catalogue_bundle_payload(bundle: AgentCatalogueBundle) -> dict[str, Any]:
    """Return one catalogue bundle's API response payload."""
    content = bundle_content(bundle)
    compatible_stack_names = catalogue_bundle_compatible_stack_names(bundle.compatible_stack_tuples)
    available_versions = list_agent_catalogue_bundle_versions(bundle.identifier)
    return {
        "identifier": bundle.identifier,
        "name": content["name"],
        "kind": bundle.kind,
        "version": bundle.version,
        "digest": bundle_digest(bundle),
        "provenance_class": SOURCE_PROVENANCE_CLASS,
        "description": content["description"],
        "prompt_template": content["prompt_template"],
        "agent_commands": content["agent_commands"],
        "required_environment_capabilities": content["required_environment_capabilities"],
        "connector_type_refs": content["connector_type_refs"],
        "compatible_stack_tuples": list(bundle.compatible_stack_tuples),
        "compatible_stack_names": list(compatible_stack_names),
        "required_capabilities": [requirement.capability for requirement in bundle.required_capabilities],
        "deprecated": bundle.deprecated,
        "deprecation_notice": bundle.deprecation_notice,
        "replaced_by_version": bundle.replaced_by_version,
        "available_versions": [_version_payload(version_bundle) for version_bundle in available_versions],
    }


def agent_content_diverged(**content: Any) -> bool:
    source_digest = str(content.pop("source_digest"))
    current = normalised_content(**content)
    return content_digest(current) != source_digest


async def create_agent_from_catalogue_bundle(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    account_id: uuid.UUID,
    bundle: AgentCatalogueBundle,
) -> Agent:
    content = bundle_content(bundle)
    return await create_agent(
        session,
        org_id=org_id,
        account_id=account_id,
        name=content["name"],
        prompt_template=content["prompt_template"],
        description=content["description"],
        agent_commands=content["agent_commands"],
        required_environment_capabilities=content["required_environment_capabilities"],
        connector_type_refs=content["connector_type_refs"],
        catalogue_source=catalogue_source_payload(bundle),
    )


__all__ = [
    "BUNDLE_KIND_PERSONA",
    "BUNDLE_KIND_RUNTIME",
    "CATALOGUE_BUNDLE_CONTENT_VERSIONS",
    "CATALOGUE_BUNDLE_VERSION_DEFAULT",
    "SOURCE_PROVENANCE_CLASS",
    "AgentCatalogueBundle",
    "AgentCatalogueBundleContent",
    "agent_catalogue_bundle_payload",
    "agent_content_diverged",
    "bundle_content",
    "bundle_digest",
    "catalogue_source_payload",
    "content_digest",
    "create_agent_from_catalogue_bundle",
    "get_agent_catalogue_bundle",
    "list_agent_catalogue_bundle_versions",
    "list_agent_catalogue_bundles",
    "resolve_pinned_agent_catalogue_bundle",
]
