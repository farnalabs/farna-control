"""Library entry content for the licence and dependency gate (FAR-2935).

The deterministic decision lives in :mod:`farna.core.licence_gate` (scanner,
policy, verdict, baseline). This module is the content half that ships as seed
primitives: the summary agent, the pipeline template, and the installable
collection. The model's only job is to summarise the scanner's verdict — the
prompt says so explicitly and forbids re-classifying licences, because a model
reading a manifest is not a scanner.

Baseline contract
-----------------
A baseline accepts the violations that exist when the entry is installed. It is
only captured when the installing operator explicitly accepts it, and every
baseline waiver names that operator (a real human account), the timestamp, a
reason and an expiry. Installing without acceptance writes no baseline and the
gate fails closed on the pre-existing violations — an honest day-one block is
the intended outcome, not an invented owner.
"""

from __future__ import annotations

from typing import Any

from farna.core.licence_gate.policy import (
    SEVERITY_CRITICAL,
    SEVERITY_HIGH,
    default_policy,
    policy_summary,
)

AUTHOR = "Farna Control"

#: Display name shared by the pipeline, its scanner node and the collection.
ENTRY_NAME = "Licence and Dependency Gate"

AGENT_SLUG = "licence-dependency-gate-summary-agent"
PIPELINE_SLUG = "licence-dependency-gate-pipeline"
COLLECTION_SLUG = "licence-dependency-gate"

#: The install-time key under which the operator's baseline acceptance is
#: supplied. Mirrors the tier-backend mapping convention: an entry is shared
#: across organisations, so the decision is captured per install.
INSTALL_CONFIG_KEY = "licence_gate_baseline"

#: The run-input key that carries the scanner's verdict to the summary agent.
VERDICT_INPUT_KEY = "licence_gate_verdict"

#: Optional run-input key carrying explicit package -> licence metadata.
INVENTORY_INPUT_KEY = "licence_inventory"

#: Stable node ids in the seeded graph (the scanner runs before the reporter).
SCANNER_NODE_ID = "licence-gate-scanner"
REPORTER_NODE_ID = "licence-gate-reporter"

#: The run-input key that carries the manifest map to the deterministic scanner.
MANIFEST_INPUT_KEY = "dependency_manifests"

_INSTALL_CONFIG: dict[str, Any] = {
    "install_step": ("Review the scanner's current violations before installing. If you accept them as the baseline, supply the explicit acceptance for this install; otherwise no baseline is written and the gate fails closed on every pre-existing violation."),
    "config_key": INSTALL_CONFIG_KEY,
    "requires_explicit_acceptance": True,
    "owner": "The installing operator's account (identity and timestamp are captured on every baseline waiver).",
    "waiver_fields": ["owner", "created_at", "reason", "expires_at", "policy_version"],
    "baseline_expiry_days": default_policy().baseline_expiry_days,
}

VERDICT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["verdict", "policy_version", "baseline", "blocking", "summary"],
    "properties": {
        "verdict": {
            "type": "string",
            "enum": ["pass", "fail"],
            "description": "The deterministic gate verdict. Reproduce it; do not recompute it.",
        },
        "policy_version": {
            "type": "string",
            "description": "The policy version recorded with this verdict.",
        },
        "verdict_hash": {
            "type": "string",
            "description": "Deterministic hash of the scan, policy and waiver state.",
        },
        "baseline": {
            "type": "array",
            "description": "Pre-existing violations accepted in the baseline. Put this FIRST in the report.",
            "items": {"type": "object"},
        },
        "blocking": {
            "type": "array",
            "description": "New violations that block the gate.",
            "items": {"type": "object"},
        },
        "waived": {
            "type": "array",
            "description": "Blocking findings suppressed by an active explicit waiver.",
            "items": {"type": "object"},
        },
        "expired_waivers": {
            "type": "array",
            "description": "Findings whose only waiver has expired (so they no longer suppress).",
            "items": {"type": "object"},
        },
        "summary": {"type": "string", "description": "Two to three sentence summary of the verdict."},
    },
    "additionalProperties": True,
}

AGENT: dict[str, Any] = {
    "name": "Licence Gate Reporter",
    "description": ("Summarises the deterministic licence and dependency gate verdict. The scanner has already parsed the manifests and applied the versioned policy; the model only reports the result and must never re-classify a licence."),
    "node_type": "agent",
    "role": "reporter",
    "prompt_template": (
        "You are reporting the result of a deterministic licence and dependency gate.\n\n"
        "The deterministic scanner node has ALREADY parsed the dependency manifests and applied the licence policy, and it already recorded the verdict. "
        "Do NOT re-scan the manifests, guess a licence, or change any severity or verdict. "
        "A model reading a manifest is not a scanner; your only job is to explain the result below.\n\n"
        "Report, in this order:\n"
        "1. The verdict and the recorded policy version.\n"
        "2. The BASELINE list first, exactly as supplied: these are pre-existing violations the installing "
        "operator explicitly accepted. Say who accepted them and when.\n"
        "3. Any new blocking findings (these fail the gate).\n"
        "4. Any explicit waivers that suppressed a finding, and any expired waivers that no longer suppress.\n\n"
        "If the verdict is fail, say clearly that the change introduces a forbidden licence or a blocking severity.\n\n"
        "Gate verdict:\n{{ input }}\n\n"
        f"Scanner verdict object (authoritative, do not recompute):\n{{{{ run_context.{VERDICT_INPUT_KEY} }}}}\n\n"
        "End with a JSON object matching the output schema."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            MANIFEST_INPUT_KEY: {
                "type": "object",
                "description": "Repo-relative manifest path -> file text, supplied to the deterministic scanner.",
            },
            VERDICT_INPUT_KEY: {
                "type": "object",
                "description": "The deterministic scanner verdict. Required; the agent never recomputes it.",
            },
        },
    },
    "output_schema_json": VERDICT_SCHEMA,
    "tags": ["licence", "license", "compliance", "dependencies", "gate", "security", "library"],
    "version": "1.0.0",
    "author": AUTHOR,
}

PIPELINE: dict[str, Any] = {
    "name": ENTRY_NAME,
    "description": (
        "Blocks a change that introduces a forbidden licence or a blocking severity. A deterministic scanner "
        "parses manifests and lockfiles locally, a versioned policy decides, and baseline waivers accept only the "
        "violations that existed at install. The model only summarises; the baseline appears first in the report. "
        "Every run must supply the manifest snapshot as run input under 'dependency_manifests' (with optional "
        "'licence_inventory'); a run without it fails closed."
    ),
    "version": "1.0.0",
    "author": AUTHOR,
    "tags": ["licence", "license", "compliance", "dependencies", "gate", "security", "pipeline_template"],
    "agents": [
        {
            "name": AGENT["name"],
            "description": AGENT["description"],
            "prompt_template": AGENT["prompt_template"],
            "input_schema": AGENT["input_schema"],
            "output_schema": VERDICT_SCHEMA,
        },
    ],
    "graph_nodes": [
        {
            "id": SCANNER_NODE_ID,
            "node_type": "licence_gate",
            "label": ENTRY_NAME,
            "position": {"x": 50, "y": 100},
            "manifest_input_key": MANIFEST_INPUT_KEY,
            "licence_inventory_input_key": INVENTORY_INPUT_KEY,
            "description": ("Reads run input 'dependency_manifests' (repo-relative path -> file text) and evaluates the versioned policy. A run that does not supply it fails closed."),
        },
        {
            "id": REPORTER_NODE_ID,
            "node_type": "agent",
            "agent_index": 0,
            "label": AGENT["name"],
            "position": {"x": 350, "y": 100},
            "input_schema_json": AGENT["input_schema"],
            "output_schema_json": VERDICT_SCHEMA,
        },
    ],
    "edges": [
        {"source_node_id": SCANNER_NODE_ID, "target_node_id": REPORTER_NODE_ID, "edge_type": "normal"},
    ],
    "connector_type_refs": [],
    "schema_refs": [],
    "category": "security",
}

COLLECTION: dict[str, Any] = {
    "name": ENTRY_NAME,
    "description": (
        "Block a change that introduces a forbidden licence or a blocking severity. The scanner is deterministic "
        "and offline (manifests, lockfiles and licence metadata), the policy is versioned and recorded with every "
        "verdict, and a baseline captured at install accepts only the violations that already existed. Run-input "
        "contract: every run must supply the manifest snapshot under 'dependency_manifests' (and may supply "
        "'licence_inventory'); a run without it fails closed rather than assuming an empty manifest set."
    ),
    "version": "1.0.0",
    "author": AUTHOR,
    "tags": ["library_collection", "licence", "license", "compliance", "dependencies", "gate", "security", "quick-start"],
    "trust_header": {"source": "modulo", "verified": True},
    "manifest_pins": [
        {"slug": AGENT_SLUG, "version": "1.0"},
        {"slug": PIPELINE_SLUG, "version": "1.0"},
    ],
    "connector_requirements": [],
    "policy": policy_summary(),
    "install_config": _INSTALL_CONFIG,
    INSTALL_CONFIG_KEY: _INSTALL_CONFIG,
    "scanner": {
        "deterministic": True,
        "network": "none",
        "supported_manifests": [
            "requirements*.txt",
            "package.json",
            "package-lock.json",
            "pyproject.toml",
            "Cargo.toml",
            "go.mod",
            "composer.json",
            "licence-inventory.json",
        ],
        "run_input_keys": {"manifests": MANIFEST_INPUT_KEY, "licence_inventory": INVENTORY_INPUT_KEY},
        "run_input_contract": {
            "required": {MANIFEST_INPUT_KEY: "Repo-relative manifest/lockfile path -> file text. A run without it fails closed."},
            "optional": {INVENTORY_INPUT_KEY: "Package -> licence metadata; a reviewed override for missing lockfile metadata."},
        },
        "severities": [SEVERITY_CRITICAL, SEVERITY_HIGH],
        "model_role": "summarise the verdict only; never re-classify a licence",
    },
    "waiver_contract": {
        "owner": "a real operator account",
        "date": "captured at creation",
        "reason": "required, non-empty",
        "expiry": "required; an expired waiver suppresses nothing",
        "policy_version": "recorded with the verdict and the baseline",
    },
}


def entry_declares_licence_gate_baseline(content: dict[str, Any] | None) -> bool:
    """True when a collection entry declares the baseline install step."""
    if not isinstance(content, dict):
        return False
    return isinstance(content.get(INSTALL_CONFIG_KEY), dict) or isinstance(content.get("install_config"), dict)


__all__ = [
    "AGENT",
    "AGENT_SLUG",
    "COLLECTION",
    "COLLECTION_SLUG",
    "INSTALL_CONFIG_KEY",
    "MANIFEST_INPUT_KEY",
    "PIPELINE",
    "PIPELINE_SLUG",
    "VERDICT_INPUT_KEY",
    "VERDICT_SCHEMA",
    "entry_declares_licence_gate_baseline",
]
