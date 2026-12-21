"""Farna Agents resolution entry points: resolved model, bundle and digests.

Resolves one harness agent version against its exact published parent chain and
produces the immutable artefacts written at publish: the canonical internal
``resolved_json`` with ``resolved_digest`` and the runner-facing ``bundle_text``
with ``bundle_digest``, plus per-field preview provenance.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from farna.core.agent_bundle import build_resolved_model_with_digest, build_runner_bundle
from farna.core.agent_composition import (
    AgentIdentity,
    AgentVersionInput,
    SnippetVersionInput,
    resolve_composition,
)

__all__ = ["AgentResolution", "preview_agent_version", "resolve_agent_version"]


@dataclass(frozen=True)
class AgentResolution:
    """Resolved agent version artefacts ready to persist on the immutable version row."""

    resolved_json: dict[str, Any]
    resolved_digest: str
    bundle_text: str
    bundle_digest: str
    provenance: Mapping[str, Any]


def resolve_agent_version(
    version: AgentVersionInput,
    ancestors: Mapping[str, AgentVersionInput],
    *,
    snippets: Mapping[str, SnippetVersionInput],
    identity: AgentIdentity,
    resolved_model_id: str,
) -> AgentResolution:
    """Resolve a version and its ancestors into resolved_json, bundle bytes and both digests."""
    composition = resolve_composition(version, ancestors, snippets=snippets)
    resolved_model, resolved_digest = build_resolved_model_with_digest(composition, identity, resolved_model_id)
    bundle = build_runner_bundle(composition, identity, resolved_model_id)
    return AgentResolution(
        resolved_json=resolved_model,
        resolved_digest=resolved_digest,
        bundle_text=bundle.bundle_text,
        bundle_digest=bundle.bundle_digest,
        provenance=composition.provenance,
    )


def preview_agent_version(
    version: AgentVersionInput,
    ancestors: Mapping[str, AgentVersionInput],
    *,
    snippets: Mapping[str, SnippetVersionInput],
    identity: AgentIdentity,
    resolved_model_id: str,
) -> AgentResolution:
    """Preview a draft or version using the same resolver, including version/parent/snippet/override/removed provenance."""
    return resolve_agent_version(version, ancestors, snippets=snippets, identity=identity, resolved_model_id=resolved_model_id)
