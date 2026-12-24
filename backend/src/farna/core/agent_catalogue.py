from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass
from typing import Any, Final, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from farna.catalogue_bundle_requirements import CATALOGUE_BUNDLE_REQUIREMENTS, CatalogueCapabilityRequirement
from farna.db.crud.agent import create_agent
from farna.db.models.agent import Agent
from farna.provenance_classes import ProvenanceClass

BundleKind = Literal["runtime", "persona"]

BUNDLE_KIND_RUNTIME: Final[str] = "runtime"
BUNDLE_KIND_PERSONA: Final[str] = "persona"
CATALOGUE_BUNDLE_VERSION: Final[str] = "1.0.0"
SOURCE_PROVENANCE_CLASS: Final[str] = ProvenanceClass.OBSERVED.value


@dataclass(frozen=True, slots=True)
class AgentCatalogueBundle:
    """One immutable prebuilt bundle listed by the Agents catalogue."""

    identifier: str
    name: str
    kind: BundleKind
    version: str
    description: str
    prompt_template: str
    agent_commands: tuple[str, ...] = ()
    required_environment_capabilities: tuple[str, ...] = ()
    connector_type_refs: tuple[dict[str, Any], ...] = ()
    supported_stack_tuple: str = ""
    required_capabilities: tuple[CatalogueCapabilityRequirement, ...] = ()


def _catalogue_bundle(
    *,
    identifier: str,
    name: str,
    kind: BundleKind,
    description: str,
    prompt_template: str,
    agent_commands: tuple[str, ...] = (),
    required_environment_capabilities: tuple[str, ...] = (),
) -> AgentCatalogueBundle:
    requirements = CATALOGUE_BUNDLE_REQUIREMENTS[identifier]
    return AgentCatalogueBundle(
        identifier=identifier,
        name=name,
        kind=kind,
        version=CATALOGUE_BUNDLE_VERSION,
        description=description,
        prompt_template=prompt_template,
        agent_commands=agent_commands,
        required_environment_capabilities=required_environment_capabilities,
        supported_stack_tuple=requirements.supported_stack_tuple,
        required_capabilities=requirements.required_capabilities,
    )


_CATALOGUE_BUNDLES: tuple[AgentCatalogueBundle, ...] = (
    _catalogue_bundle(
        identifier="runtime-repository",
        name="Repository Runtime",
        kind="runtime",
        description=("Starts each run with a short repository status check, then hands the checked-out workspace to the agent prompt."),
        prompt_template=("You are working inside a checked-out repository workspace. Read the repository before changing it, and report what you inspected and what you changed."),
        agent_commands=("git status --short",),
        required_environment_capabilities=("git",),
    ),
    _catalogue_bundle(
        identifier="runtime-review-workspace",
        name="Review Workspace Runtime",
        kind="runtime",
        description=("Prepares a read-only review pass over the current changes so the agent can inspect the diff before reporting findings."),
        prompt_template=("You are reviewing the current repository changes. Inspect the diff and report a clear decision with the evidence behind it."),
        agent_commands=("git diff --stat",),
        required_environment_capabilities=("git",),
    ),
    _catalogue_bundle(
        identifier="persona-pull-request-reviewer",
        name="Pull Request Reviewer",
        kind="persona",
        description=("Reviews a pull request and returns a decision, the reason for it and any blocking findings with file and line references."),
        prompt_template=("You review a pull request diff. Return a clear decision, explain the reason for it, and list each blocking finding with its file and line. Do not edit the code."),
    ),
    _catalogue_bundle(
        identifier="persona-specification-implementer",
        name="Specification Implementer",
        kind="persona",
        description=("Implements a written specification in the repository, runs the repository's checks and reports the changes and results."),
        prompt_template=("You implement a written specification in this repository. Make the smallest complete change, run the repository's tests, and report what changed and what passed."),
    ),
)

_BUNDLES_BY_IDENTIFIER: Final[dict[str, AgentCatalogueBundle]] = {bundle.identifier: bundle for bundle in _CATALOGUE_BUNDLES}


def list_agent_catalogue_bundles() -> tuple[AgentCatalogueBundle, ...]:
    """Return every shipped Agents catalogue bundle in display order."""
    return _CATALOGUE_BUNDLES


def get_agent_catalogue_bundle(identifier: str) -> AgentCatalogueBundle | None:
    """Return one bundle by identifier, or ``None`` when it is unknown."""
    return _BUNDLES_BY_IDENTIFIER.get(identifier)


def _normalised_uuid(value: Any) -> str | None:
    return str(value) if value is not None else None


def _normalised_content(**content: Any) -> dict[str, Any]:
    commands = list(content["agent_commands"]) if content["agent_commands"] else None
    input_id = _normalised_uuid(content["input_schema_id"])
    output_id = _normalised_uuid(content["output_schema_id"])
    return {
        "name": content["name"],
        "description": content["description"],
        "is_executable": content["is_executable"],
        "prompt_template": content["prompt_template"],
        "model_backend_id": _normalised_uuid(content["model_backend_id"]),
        "input_schema_id": input_id,
        "input_schema_version": content["input_schema_version"] if input_id else None,
        "output_schema_id": output_id,
        "output_schema_version": content["output_schema_version"] if output_id else None,
        "template_id": _normalised_uuid(content["template_id"]),
        "parameter_schema_id": _normalised_uuid(content["parameter_schema_id"]),
        "schema_profile": content["schema_profile"],
        "agent_commands": commands,
        "required_environment_capabilities": list(content["required_environment_capabilities"] or ()),
        "connector_type_refs": list(content["connector_type_refs"] or ()),
        "checks": content["checks"],
        "retry_policy": dict(content["retry_policy"] or {}),
        "token_budget": content["token_budget"],
        "max_input_length": content["max_input_length"],
        "prompt_always_visible": content["prompt_always_visible"],
    }


def bundle_content(bundle: AgentCatalogueBundle) -> dict[str, Any]:
    """Return the canonical Agent configuration a bundle materialises."""
    return _normalised_content(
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


def content_digest(content: dict[str, Any]) -> str:
    """Return the ``sha256:`` digest of canonical JSON content."""
    encoded = json.dumps(content, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return f"sha256:{hashlib.sha256(encoded).hexdigest()}"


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


def agent_catalogue_bundle_payload(bundle: AgentCatalogueBundle) -> dict[str, Any]:
    """Return one catalogue bundle's API response payload."""
    content = bundle_content(bundle)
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
        "supported_stack_tuple": bundle.supported_stack_tuple,
        "required_capabilities": [requirement.capability for requirement in bundle.required_capabilities],
    }


def agent_content_diverged(**content: Any) -> bool:
    source_digest = str(content.pop("source_digest"))
    current = _normalised_content(**content)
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
        name=content["name"],
        account_id=account_id,
        prompt_template=content["prompt_template"],
        description=content["description"],
        agent_commands=content["agent_commands"],
        required_environment_capabilities=content["required_environment_capabilities"],
        connector_type_refs=content["connector_type_refs"],
        catalogue_source=catalogue_source_payload(bundle),
    )
