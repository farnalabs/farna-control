"""Immutable content of every shipped Agents catalogue bundle version.

This is a dependency-free leaf shared by the lifecycle declarations
(``farna.catalogue_bundle_requirements``) and the catalogue materialisation
layer (``farna.core.agent_catalogue``). Each bundle version declares its exact
Agent configuration content here so the lifecycle pin resolver can verify the
content digest before any run mints a catalogue-sourced Agent.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any, Final, Literal

BundleKind = Literal["runtime", "persona"]

BUNDLE_KIND_RUNTIME: Final[str] = "runtime"
BUNDLE_KIND_PERSONA: Final[str] = "persona"
CATALOGUE_BUNDLE_VERSION: Final[str] = "1.0.0"


@dataclass(frozen=True, slots=True)
class AgentCatalogueBundleContent:
    """One immutable prebuilt bundle version's materialised Agent configuration."""

    identifier: str
    name: str
    kind: BundleKind
    description: str
    prompt_template: str
    agent_commands: tuple[str, ...] = ()
    required_environment_capabilities: tuple[str, ...] = ()
    connector_type_refs: tuple[dict[str, Any], ...] = ()


CATALOGUE_BUNDLE_CONTENT_VERSIONS: dict[tuple[str, str], AgentCatalogueBundleContent] = {
    ("runtime-repository", CATALOGUE_BUNDLE_VERSION): AgentCatalogueBundleContent(
        identifier="runtime-repository",
        name="Repository Runtime",
        kind="runtime",
        description="Starts each run with a short repository status check, then hands the checked-out workspace to the agent prompt.",
        prompt_template="You are working inside a checked-out repository workspace. Read the repository before changing it, and report what you inspected and what you changed.",
        agent_commands=("git status --short",),
        required_environment_capabilities=("git",),
    ),
    ("runtime-review-workspace", CATALOGUE_BUNDLE_VERSION): AgentCatalogueBundleContent(
        identifier="runtime-review-workspace",
        name="Review Workspace Runtime",
        kind="runtime",
        description="Prepares a read-only review pass over the current changes so the agent can inspect the diff before reporting findings.",
        prompt_template="You are reviewing the current repository changes. Inspect the diff and report a clear decision with the evidence behind it.",
        agent_commands=("git diff --stat",),
        required_environment_capabilities=("git",),
    ),
    ("persona-pull-request-reviewer", CATALOGUE_BUNDLE_VERSION): AgentCatalogueBundleContent(
        identifier="persona-pull-request-reviewer",
        name="Pull Request Reviewer",
        kind="persona",
        description="Reviews a pull request and returns a decision, the reason for it and any blocking findings with file and line references.",
        prompt_template="You review a pull request diff. Return a clear decision, explain the reason for it, and list each blocking finding with its file and line. Do not edit the code.",
    ),
    ("persona-specification-implementer", CATALOGUE_BUNDLE_VERSION): AgentCatalogueBundleContent(
        identifier="persona-specification-implementer",
        name="Specification Implementer",
        kind="persona",
        description="Implements a written specification in the repository, runs the repository's checks and reports the changes and results.",
        prompt_template="You implement a written specification in this repository. Make the smallest complete change, run the repository's tests, and report what changed and what passed.",
    ),
}


def get_catalogue_bundle_content(identifier: str, version: str) -> AgentCatalogueBundleContent | None:
    """Return one exact bundle version's declared content, or ``None`` when absent."""
    return CATALOGUE_BUNDLE_CONTENT_VERSIONS.get((identifier, version))


def normalised_content(**content: Any) -> dict[str, Any]:
    """Return the canonical Agent configuration dict for content digesting."""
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


def _normalised_uuid(value: Any) -> str | None:
    return str(value) if value is not None else None


def bundle_record_content(content: AgentCatalogueBundleContent) -> dict[str, Any]:
    """Return the canonical Agent configuration a bundle content record materialises."""
    return normalised_content(
        name=content.name,
        description=content.description,
        is_executable=True,
        prompt_template=content.prompt_template,
        model_backend_id=None,
        input_schema_id=None,
        input_schema_version=None,
        output_schema_id=None,
        output_schema_version=None,
        template_id=None,
        parameter_schema_id=None,
        schema_profile=None,
        agent_commands=content.agent_commands,
        required_environment_capabilities=content.required_environment_capabilities,
        connector_type_refs=content.connector_type_refs,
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


def bundle_content_digest(content: AgentCatalogueBundleContent) -> str:
    """Return the canonical content digest of one declared bundle content record."""
    return content_digest(bundle_record_content(content))


__all__ = [
    "BUNDLE_KIND_PERSONA",
    "BUNDLE_KIND_RUNTIME",
    "CATALOGUE_BUNDLE_CONTENT_VERSIONS",
    "CATALOGUE_BUNDLE_VERSION",
    "AgentCatalogueBundleContent",
    "BundleKind",
    "bundle_content_digest",
    "bundle_record_content",
    "content_digest",
    "get_catalogue_bundle_content",
    "normalised_content",
]
