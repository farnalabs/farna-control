"""Prebuilt runtime and persona bundles for the buyer-facing Agents catalogue.

An **Agents** bundle is a shipped, read-only starting point for an existing
``Agent`` definition. Copying a bundle creates an editable ``Agent`` row that
records which bundle it came from (identifier, version and content digest) in
``agents.catalogue_source``. The provenance is never editable through the Agent
API, so it survives every later edit, and divergence is derived by re-hashing
the copy's current configuration against the recorded source digest.

The digest covers the bundle's materialised Agent configuration (name,
description, prompt, commands, required capabilities and connector refs), so
the same canonicalisation can hash both the shipped bundle and an edited copy.
A bundle is read-only: the catalogue has no ratings, purchasing, listing or
other commerce behaviour (AGT-01..AGT-03).
"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass
from typing import Any, Final, Literal

from sqlalchemy.ext.asyncio import AsyncSession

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


_CATALOGUE_BUNDLES: tuple[AgentCatalogueBundle, ...] = (
    AgentCatalogueBundle(
        identifier="runtime-repository",
        name="Repository Runtime",
        kind="runtime",
        version=CATALOGUE_BUNDLE_VERSION,
        description=("Starts each run with a short repository status check, then hands the checked-out workspace to the agent prompt."),
        prompt_template=("You are working inside a checked-out repository workspace. Read the repository before changing it, and report what you inspected and what you changed."),
        agent_commands=("git status --short",),
        required_environment_capabilities=("git",),
    ),
    AgentCatalogueBundle(
        identifier="runtime-review-workspace",
        name="Review Workspace Runtime",
        kind="runtime",
        version=CATALOGUE_BUNDLE_VERSION,
        description=("Prepares a read-only review pass over the current changes so the agent can inspect the diff before reporting findings."),
        prompt_template=("You are reviewing the current repository changes. Inspect the diff and report a clear decision with the evidence behind it."),
        agent_commands=("git diff --stat",),
        required_environment_capabilities=("git",),
    ),
    AgentCatalogueBundle(
        identifier="persona-pull-request-reviewer",
        name="Pull Request Reviewer",
        kind="persona",
        version=CATALOGUE_BUNDLE_VERSION,
        description=("Reviews a pull request and returns a decision, the reason for it and any blocking findings with file and line references."),
        prompt_template=("You review a pull request diff. Return a clear decision, explain the reason for it, and list each blocking finding with its file and line. Do not edit the code."),
    ),
    AgentCatalogueBundle(
        identifier="persona-specification-implementer",
        name="Specification Implementer",
        kind="persona",
        version=CATALOGUE_BUNDLE_VERSION,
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


def _normalised_content(
    *,
    name: str,
    description: str | None,
    is_executable: bool,
    prompt_template: str,
    model_backend_id: Any,
    input_schema_id: Any,
    input_schema_version: str | None,
    output_schema_id: Any,
    output_schema_version: str | None,
    template_id: Any,
    parameter_schema_id: Any,
    schema_profile: str | None,
    agent_commands: list[str] | tuple[str, ...] | None,
    required_environment_capabilities: list[str] | tuple[str, ...] | None,
    connector_type_refs: list[dict[str, Any]] | tuple[dict[str, Any], ...] | None,
    checks: list[dict[str, Any]] | None,
    retry_policy: dict[str, Any] | None,
    token_budget: int | None,
    max_input_length: int | None,
    prompt_always_visible: bool,
) -> dict[str, Any]:
    commands = list(agent_commands) if agent_commands else None
    input_id = _normalised_uuid(input_schema_id)
    output_id = _normalised_uuid(output_schema_id)
    return {
        "name": name,
        "description": description,
        "is_executable": is_executable,
        "prompt_template": prompt_template,
        "model_backend_id": _normalised_uuid(model_backend_id),
        "input_schema_id": input_id,
        "input_schema_version": input_schema_version if input_id else None,
        "output_schema_id": output_id,
        "output_schema_version": output_schema_version if output_id else None,
        "template_id": _normalised_uuid(template_id),
        "parameter_schema_id": _normalised_uuid(parameter_schema_id),
        "schema_profile": schema_profile,
        "agent_commands": commands,
        "required_environment_capabilities": list(required_environment_capabilities or ()),
        "connector_type_refs": list(connector_type_refs or ()),
        "checks": checks,
        "retry_policy": dict(retry_policy or {}),
        "token_budget": token_budget,
        "max_input_length": max_input_length,
        "prompt_always_visible": prompt_always_visible,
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
    }


def agent_content_diverged(
    *,
    name: str,
    description: str | None,
    is_executable: bool,
    prompt_template: str,
    model_backend_id: Any,
    input_schema_id: Any,
    input_schema_version: str | None,
    output_schema_id: Any,
    output_schema_version: str | None,
    template_id: Any,
    parameter_schema_id: Any,
    schema_profile: str | None,
    agent_commands: list[str] | None,
    required_environment_capabilities: list[str],
    connector_type_refs: list[dict[str, Any]],
    checks: list[dict[str, Any]] | None,
    retry_policy: dict[str, Any] | None,
    token_budget: int | None,
    max_input_length: int | None,
    prompt_always_visible: bool,
    source_digest: str,
) -> bool:
    """Hash shape used by ``AgentResponse``'s derived divergence field."""
    current = _normalised_content(
        name=name,
        description=description,
        is_executable=is_executable,
        prompt_template=prompt_template,
        model_backend_id=model_backend_id,
        input_schema_id=input_schema_id,
        input_schema_version=input_schema_version,
        output_schema_id=output_schema_id,
        output_schema_version=output_schema_version,
        template_id=template_id,
        parameter_schema_id=parameter_schema_id,
        schema_profile=schema_profile,
        agent_commands=agent_commands,
        required_environment_capabilities=required_environment_capabilities,
        connector_type_refs=connector_type_refs,
        checks=checks,
        retry_policy=retry_policy,
        token_budget=token_budget,
        max_input_length=max_input_length,
        prompt_always_visible=prompt_always_visible,
    )
    return content_digest(current) != source_digest


async def create_agent_from_catalogue_bundle(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    account_id: uuid.UUID,
    bundle: AgentCatalogueBundle,
) -> Agent:
    """Create an editable Agent copy from a catalogue bundle.

    The copy goes through the shared ``create_agent`` CRUD and carries the
    immutable source provenance in ``catalogue_source``; nothing in the Agent
    API can write that column later. The copy starts byte-identical to the
    bundle's materialised configuration, so it reports as matching its source
    until its first edit.
    """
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
