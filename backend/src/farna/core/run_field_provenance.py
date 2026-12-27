"""Per-field provenance table carried on every run surface (PROV-04).

A run record's facts do not all arrive the same way. This module builds the
run's per-field provenance table with the closed Beta reference-stack
vocabulary — ``observed``, ``derived with method``, ``reported with author``
and ``unavailable with reason`` — so the API response, the run record
interface, the first-run receipt and the signed evidence-pack run record carry
the SAME records without collapsing a class or dropping its qualifier.

The builder reads only stored run columns (never live configuration or a
credential) and is deterministic: the API detail response and the evidence
export compose the same table for the same row.
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from farna.core.capability_manifest.provenance import ProvenanceClass, ProvenanceRecord
from farna.core.secret_patterns import mask_secret_values_in_text

__all__ = [
    "AGENT_PROVENANCE_SCHEMA_VERSION",
    "AgentBootstrapFailure",
    "AgentObservedExit",
    "AgentPinFileProvenance",
    "AgentPinMcpProvenance",
    "AgentPinProvenance",
    "AgentPinSnippetProvenance",
    "AgentProvenanceObserved",
    "AgentProvenanceReported",
    "AgentReportedOutput",
    "RunAgentProvenance",
    "agent_pins_malformed",
    "bootstrap_failure_for_error_code",
    "bootstrap_stage_for_error_code",
    "build_run_agent_provenance",
    "build_run_field_provenance",
    "canonicalize_run_error_code",
    "canonicalize_run_record_error_code",
    "serialize_run_agent_provenance",
    "serialize_run_field_provenance",
]

AGENT_PROVENANCE_SCHEMA_VERSION = 1
AUTHOR_AGENT = "agent"
AGENT_PROVENANCE_CLASS_DERIVED = "derived"
AGENT_PROVENANCE_CLASS_OBSERVED = "observed"
AGENT_PROVENANCE_CLASS_REPORTED = "reported"
BOOTSTRAP_STAGE_FETCH = "fetch"
BOOTSTRAP_STAGE_BOOTSTRAP = "bootstrap"
_FETCH_STAGE_BOOTSTRAP_CODES = frozenset(
    {
        "bootstrap.control_url_missing",
        "bootstrap.control_url_invalid",
        "bootstrap.token_missing",
    }
)
_BOOTSTRAP_ERROR_PREFIX = "bootstrap."
_AGENT_BUNDLE_ERROR_PREFIX = "agent_bundle."
_BOOTSTRAP_FETCH_RAW_CODES = frozenset({"digest_mismatch", "missing_config"})
_MAX_REPORTED_SUMMARY_CHARS = 2000
_MAX_REPORTED_PR_URL_CHARS = 2048


class AgentPinSnippetProvenance(BaseModel):
    """Derived snapshot fact: one resolved snippet pin (no bodies, no secrets)."""

    model_config = ConfigDict(extra="ignore")

    field: str | None = None
    target_key: str | None = None
    snippet_id: str | None = None
    snippet_version_id: str | None = None
    kind: str | None = None
    slug: str | None = None
    body_sha256: str | None = None
    origin: str | None = None
    version_id: str | None = None


class AgentPinFileProvenance(BaseModel):
    """Derived snapshot fact: one resolved file pin (path and digest only)."""

    model_config = ConfigDict(extra="ignore")

    path: str | None = None
    sha256: str | None = None
    origin: str | None = None
    version_id: str | None = None


class AgentPinMcpProvenance(BaseModel):
    """Derived snapshot fact: one pinned MCP server reference (never credentials)."""

    model_config = ConfigDict(extra="ignore")

    mcp_server_id: str | None = None
    tools_hash: str | None = None
    allowed_tools: list[str] = Field(default_factory=list)
    transport: str | None = None
    origin: str | None = None
    version_id: str | None = None


class AgentPinProvenance(BaseModel):
    """Derived snapshot facts for one node's pinned agent version.

    Every value comes from the run's frozen snapshot pin (``agent_pins_json``
    plus ``environment_profile_pins_json``). Secret references, vault key names,
    values and tokens are never part of this model: the pin summary carries
    none, and the typed fields below are an allowlist.
    """

    model_config = ConfigDict(extra="ignore")

    node_id: str
    agent_id: str
    agent_name: str | None = None
    agent_version_id: str
    agent_version_no: int | None = None
    parent_version_id: str | None = None
    kind: str | None = None
    harness: str | None = None
    model_class: str | None = None
    model_id: str | None = None
    bootstrap_version_requirement: str | None = None
    bootstrap_target: str | None = None
    resolved_digest: str | None = None
    bundle_digest: str | None = None
    capabilities: list[str] = Field(default_factory=list)
    snippets: list[AgentPinSnippetProvenance] = Field(default_factory=list)
    files: list[AgentPinFileProvenance] = Field(default_factory=list)
    mcp_servers: list[AgentPinMcpProvenance] = Field(default_factory=list)
    node_addendum_hash: str | None = None
    environment_profile_id: str | None = None
    environment_profile_scope_source: str | None = None
    environment_profile_runtime_digest: str | None = None
    provenance_class: str = AGENT_PROVENANCE_CLASS_DERIVED


class AgentBootstrapFailure(BaseModel):
    """Observed typed bootstrap/agent-bundle failure code and its stage."""

    model_config = ConfigDict(extra="forbid")

    code: str
    stage: str | None = None


class AgentObservedExit(BaseModel):
    """Observed runner exit code for one pinned node (from stored telemetry)."""

    model_config = ConfigDict(extra="forbid")

    node_id: str
    exit_code: int


class AgentProvenanceObserved(BaseModel):
    """Observed run/runner facts; never agent-reported output."""

    model_config = ConfigDict(extra="forbid")

    provenance_class: str = AGENT_PROVENANCE_CLASS_OBSERVED
    run_status: str | None = None
    error_code: str | None = None
    bootstrap_outcome: str | None = None
    bootstrap_failure: AgentBootstrapFailure | None = None
    exit_codes: list[AgentObservedExit] = Field(default_factory=list)


class AgentReportedOutput(BaseModel):
    """Agent-reported ``output.json`` fields (reported, never observed)."""

    model_config = ConfigDict(extra="forbid")

    node_id: str
    status: str | None = None
    summary: str | None = None
    pr_url: str | None = None


class AgentProvenanceReported(BaseModel):
    """The agent-reported output block, with its author qualifier."""

    model_config = ConfigDict(extra="forbid")

    provenance_class: str = AGENT_PROVENANCE_CLASS_REPORTED
    author: str = AUTHOR_AGENT
    outputs: list[AgentReportedOutput] = Field(default_factory=list)


class RunAgentProvenance(BaseModel):
    """Run provenance for Farna Agent pins, split by provenance class.

    ``pins`` are derived snapshot facts (the immutable pin the run executed),
    ``observed`` holds runner/runtime facts recorded by Farna Control, and
    ``reported`` holds the agent's own ``output.json`` claim. The classes are
    separate blocks so a consumer can never present agent-reported output as
    observed.
    """

    model_config = ConfigDict(extra="forbid")

    schema_version: int = AGENT_PROVENANCE_SCHEMA_VERSION
    pins: list[AgentPinProvenance] = Field(default_factory=list)
    observed: AgentProvenanceObserved = Field(default_factory=AgentProvenanceObserved)
    reported: AgentProvenanceReported = Field(default_factory=AgentProvenanceReported)


def bootstrap_stage_for_error_code(code: str) -> str | None:
    if code.startswith(_AGENT_BUNDLE_ERROR_PREFIX):
        return BOOTSTRAP_STAGE_FETCH
    if code in _FETCH_STAGE_BOOTSTRAP_CODES:
        return BOOTSTRAP_STAGE_FETCH
    if code.startswith(_BOOTSTRAP_ERROR_PREFIX):
        return BOOTSTRAP_STAGE_BOOTSTRAP
    return None


def _is_bootstrap_error_code(code: str) -> bool:
    from farna.core.pipeline_engine.error_codes import LEGACY_ALIASES

    alias_target = LEGACY_ALIASES.get(code)
    return bool(code.startswith((_BOOTSTRAP_ERROR_PREFIX, _AGENT_BUNDLE_ERROR_PREFIX, "agent_bundle_")) or code in _BOOTSTRAP_FETCH_RAW_CODES or (isinstance(alias_target, str) and alias_target.startswith((_BOOTSTRAP_ERROR_PREFIX, _AGENT_BUNDLE_ERROR_PREFIX))))


def canonicalize_run_error_code(code: str | None) -> str | None:
    if not isinstance(code, str):
        return None
    raw = code.strip()
    if not raw:
        return None
    from farna.core.pipeline_engine.error_codes import map_bootstrap_error_code, map_legacy_code

    if _is_bootstrap_error_code(raw):
        return map_bootstrap_error_code(raw)
    return map_legacy_code(raw)


def canonicalize_run_record_error_code(code: str | None) -> str | None:
    """Canonicalise only bootstrap codes; preserve every other code verbatim.

    The signed run record predates the shared canonical error mapping that
    FAR-3530 introduces, so a pin-less run with a legacy alias or unmapped raw
    error code must keep its historical canonical bytes and manifest digest. Bootstrap-domain codes
    still map through the same bootstrap-aware mapping as the read surfaces.
    """
    if not isinstance(code, str):
        return None
    raw = code.strip()
    if not raw or not _is_bootstrap_error_code(raw):
        return code
    from farna.core.pipeline_engine.error_codes import map_bootstrap_error_code

    return map_bootstrap_error_code(raw)


def bootstrap_failure_for_error_code(code: Any) -> AgentBootstrapFailure | None:
    if not isinstance(code, str) or not code.strip():
        return None
    raw = code.strip()
    if not _is_bootstrap_error_code(raw):
        return None
    from farna.core.pipeline_engine.error_codes import map_bootstrap_error_code

    canonical = map_bootstrap_error_code(raw)
    return AgentBootstrapFailure(code=canonical, stage=bootstrap_stage_for_error_code(canonical))


def _str_or_none(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _masked_bounded_str(value: Any, limit: int) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    return mask_secret_values_in_text(value)[:limit]


def _mapping_or_none(value: Any) -> Mapping[str, Any] | None:
    return value if isinstance(value, Mapping) else None


def _pins_nodes(raw_pins: Any) -> dict[str, Any]:
    if not isinstance(raw_pins, Mapping):
        return {}
    nodes = raw_pins.get("nodes")
    return dict(nodes) if isinstance(nodes, Mapping) else {}


def _environment_leaf(raw_env_pins: Any, node_id: str) -> Mapping[str, Any] | None:
    if not isinstance(raw_env_pins, Mapping):
        return None
    leaves = raw_env_pins.get("leaves")
    if not isinstance(leaves, Mapping):
        return None
    entry = leaves.get(node_id)
    return entry if isinstance(entry, Mapping) else None


def _snippet_pins(entries: Any) -> list[AgentPinSnippetProvenance]:
    if not isinstance(entries, list):
        return []
    pins: list[AgentPinSnippetProvenance] = []
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        pins.append(
            AgentPinSnippetProvenance(
                field=_str_or_none(entry.get("field")),
                target_key=_str_or_none(entry.get("targetKey")),
                snippet_id=_str_or_none(entry.get("snippetId")),
                snippet_version_id=_str_or_none(entry.get("snippetVersionId")),
                kind=_str_or_none(entry.get("kind")),
                slug=_str_or_none(entry.get("slug")),
                body_sha256=_str_or_none(entry.get("bodySha256")),
                origin=_str_or_none(entry.get("origin")),
                version_id=_str_or_none(entry.get("versionId")),
            )
        )
    return pins


def _file_pins(entries: Any) -> list[AgentPinFileProvenance]:
    if not isinstance(entries, list):
        return []
    pins: list[AgentPinFileProvenance] = []
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        pins.append(
            AgentPinFileProvenance(
                path=_str_or_none(entry.get("path")),
                sha256=_str_or_none(entry.get("sha256")),
                origin=_str_or_none(entry.get("origin")),
                version_id=_str_or_none(entry.get("versionId")),
            )
        )
    return pins


def _mcp_pins(entries: Any) -> list[AgentPinMcpProvenance]:
    if not isinstance(entries, list):
        return []
    pins: list[AgentPinMcpProvenance] = []
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        raw_tools = entry.get("allowedTools")
        tools = [str(tool) for tool in raw_tools if isinstance(tool, str)] if isinstance(raw_tools, list) else []
        pins.append(
            AgentPinMcpProvenance(
                mcp_server_id=_str_or_none(entry.get("mcpServerId")),
                tools_hash=_str_or_none(entry.get("toolsHash")),
                allowed_tools=tools,
                transport=_str_or_none(entry.get("transport")),
                origin=_str_or_none(entry.get("origin")),
                version_id=_str_or_none(entry.get("versionId")),
            )
        )
    return pins


def _capabilities(entry: Mapping[str, Any]) -> list[str]:
    raw = entry.get("capabilities")
    if not isinstance(raw, list):
        return []
    return [str(cap) for cap in raw if isinstance(cap, str)]


def _pin_provenance(
    node_id: str,
    entry: Mapping[str, Any],
    env_leaf: Mapping[str, Any] | None,
) -> AgentPinProvenance:
    harness = _str_or_none(entry.get("harness"))
    kind = _str_or_none(entry.get("kind"))
    version_no = entry.get("agent_version_no")
    return AgentPinProvenance(
        node_id=node_id,
        agent_id=str(entry.get("agent_id") or ""),
        agent_name=_str_or_none(entry.get("agent_name")),
        agent_version_id=str(entry.get("agent_version_id") or ""),
        agent_version_no=version_no if isinstance(version_no, int) and not isinstance(version_no, bool) else None,
        parent_version_id=_str_or_none(entry.get("parent_version_id")),
        kind=kind,
        harness=harness,
        model_class=_str_or_none(entry.get("model_class")),
        model_id=_str_or_none(entry.get("model_id")),
        bootstrap_version_requirement=_str_or_none(entry.get("bootstrap_version_requirement")),
        bootstrap_target=harness if kind == "harness" else None,
        resolved_digest=_str_or_none(entry.get("resolved_digest")),
        bundle_digest=_str_or_none(entry.get("bundle_digest")),
        capabilities=_capabilities(entry),
        snippets=_snippet_pins(entry.get("snippets")),
        files=_file_pins(entry.get("files")),
        mcp_servers=_mcp_pins(entry.get("mcp_servers")),
        node_addendum_hash=_str_or_none(entry.get("node_addendum_hash")),
        environment_profile_id=_str_or_none(env_leaf.get("effective_profile_id")) if env_leaf is not None else None,
        environment_profile_scope_source=_str_or_none(env_leaf.get("scope_source")) if env_leaf is not None else None,
        environment_profile_runtime_digest=_str_or_none(env_leaf.get("profile_runtime_digest")) if env_leaf is not None else None,
    )


def _observed_exit_codes(node_ids: list[str], telemetry: Mapping[str, Any] | None) -> list[AgentObservedExit]:
    if not isinstance(telemetry, Mapping):
        return []
    observed: list[AgentObservedExit] = []
    for node_id in node_ids:
        node_telemetry = telemetry.get(node_id)
        if not isinstance(node_telemetry, Mapping):
            continue
        raw_exit = node_telemetry.get("exit_code")
        if isinstance(raw_exit, int) and not isinstance(raw_exit, bool):
            observed.append(AgentObservedExit(node_id=node_id, exit_code=raw_exit))
    return observed


def _reported_outputs(node_ids: list[str], outputs: Mapping[str, Any] | None) -> list[AgentReportedOutput]:
    if not isinstance(outputs, Mapping):
        return []
    reported: list[AgentReportedOutput] = []
    for node_id in node_ids:
        node_output = outputs.get(node_id)
        if not isinstance(node_output, Mapping):
            continue
        status = _masked_bounded_str(node_output.get("status"), _MAX_REPORTED_SUMMARY_CHARS)
        summary = _masked_bounded_str(node_output.get("summary"), _MAX_REPORTED_SUMMARY_CHARS)
        pr_url = _masked_bounded_str(node_output.get("pr_url"), _MAX_REPORTED_PR_URL_CHARS)
        if status is None and summary is None and pr_url is None:
            continue
        reported.append(AgentReportedOutput(node_id=node_id, status=status, summary=summary, pr_url=pr_url))
    return reported


def agent_pins_malformed(snapshot: Any | None) -> bool:
    if snapshot is None:
        return False
    raw_pins = getattr(snapshot, "agent_pins_json", None)
    if raw_pins is not None:
        if not isinstance(raw_pins, Mapping):
            return True
        nodes = raw_pins.get("nodes")
        if nodes is not None:
            if not isinstance(nodes, Mapping):
                return True
            for node_id, entry in nodes.items():
                if not isinstance(node_id, str) or not node_id.strip():
                    return True
                if not isinstance(entry, Mapping):
                    return True
                agent_id = entry.get("agent_id")
                agent_version_id = entry.get("agent_version_id")
                if not isinstance(agent_id, str) or not agent_id.strip():
                    return True
                if not isinstance(agent_version_id, str) or not agent_version_id.strip():
                    return True
    raw_env = getattr(snapshot, "environment_profile_pins_json", None)
    if raw_env is not None:
        if not isinstance(raw_env, Mapping):
            return True
        leaves = raw_env.get("leaves")
        if leaves is not None:
            if not isinstance(leaves, Mapping):
                return True
            for node_id, leaf in leaves.items():
                if not isinstance(node_id, str) or not node_id.strip():
                    return True
                if not isinstance(leaf, Mapping):
                    return True
                for key in ("effective_profile_id", "scope_source", "profile_runtime_digest"):
                    value = leaf.get(key)
                    if value is not None and (not isinstance(value, str) or not value.strip()):
                        return True
    return False


def build_run_agent_provenance(
    snapshot: Any | None,
    *,
    run: Any | None = None,
    telemetry: Mapping[str, Any] | None = None,
    outputs: Mapping[str, Any] | None = None,
) -> RunAgentProvenance | None:
    raw_pins = getattr(snapshot, "agent_pins_json", None) if snapshot is not None else None
    nodes = _pins_nodes(raw_pins)
    if not nodes:
        return None
    env_pins = getattr(snapshot, "environment_profile_pins_json", None) if snapshot is not None else None
    node_ids = sorted(str(node_id) for node_id in nodes)
    pins: list[AgentPinProvenance] = []
    for node_id in node_ids:
        entry = nodes.get(node_id)
        if not isinstance(entry, Mapping):
            continue
        if not entry.get("agent_id") or not entry.get("agent_version_id"):
            continue
        pins.append(_pin_provenance(node_id, entry, _environment_leaf(env_pins, node_id)))
    if not pins:
        return None

    raw_error_code = _str_or_none(getattr(run, "error_code", None)) if run is not None else None
    resolved_error_code = canonicalize_run_error_code(raw_error_code)
    failure = bootstrap_failure_for_error_code(raw_error_code)
    observed = AgentProvenanceObserved(
        run_status=_str_or_none(getattr(run, "status", None)) if run is not None else None,
        error_code=resolved_error_code,
        bootstrap_outcome="failed" if failure is not None else None,
        bootstrap_failure=failure,
        exit_codes=_observed_exit_codes(node_ids, _mapping_or_none(telemetry)),
    )
    reported = AgentProvenanceReported(
        outputs=_reported_outputs(node_ids, _mapping_or_none(outputs)),
    )
    return RunAgentProvenance(
        pins=pins,
        observed=observed,
        reported=reported,
    )


def serialize_run_agent_provenance(
    snapshot: Any | None,
    *,
    run: Any | None = None,
    telemetry: Mapping[str, Any] | None = None,
    outputs: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    provenance = build_run_agent_provenance(snapshot, run=run, telemetry=telemetry, outputs=outputs)
    if provenance is None:
        return None
    return provenance.model_dump(mode="json")


#: Field identifiers carried by the provenance table. They mirror the run
#: record fields the table describes.
FIELD_STATUS = "status"
FIELD_TOTAL_COST_USD = "total_cost_usd"
FIELD_RUN_CLASSIFICATION_VALUE = "run_classification.value"
FIELD_DELIVERED_PR_URLS = "run_classification.delivered_pr_urls"

#: Named methods/author stamped on derived and reported records.
METHOD_TOTAL_COST_USD = "cost_components_sum"
METHOD_RUN_CLASSIFICATION = "pipeline_engine.classify_run"

#: Reasons stamped on unavailable records. Each names WHY the fact is absent.
REASON_STATUS_UNAVAILABLE = "Run status has not been recorded."
REASON_TOTAL_COST_UNAVAILABLE = "Total cost has not been reported for this run."
REASON_CLASSIFICATION_UNAVAILABLE = "Run classification has not been recorded."
REASON_DELIVERED_PRS_UNAVAILABLE = "Delivered PR URLs have not been recorded for this run."


def _classification(run: Any) -> Mapping[str, Any] | None:
    raw = getattr(run, "run_classification", None)
    return raw if isinstance(raw, Mapping) else None


def _status_record(run: Any) -> ProvenanceRecord:
    raw_status = getattr(run, "status", None)
    if isinstance(raw_status, str) and raw_status.strip():
        return ProvenanceRecord(
            field=FIELD_STATUS,
            provenance_class=ProvenanceClass.OBSERVED,
            value=raw_status,
        )
    return ProvenanceRecord(
        field=FIELD_STATUS,
        provenance_class=ProvenanceClass.UNAVAILABLE,
        reason=REASON_STATUS_UNAVAILABLE,
    )


def _classification_value_record(classification: Mapping[str, Any] | None) -> ProvenanceRecord:
    raw_value = classification.get("value") if classification is not None else None
    if isinstance(raw_value, str) and raw_value.strip():
        return ProvenanceRecord(
            field=FIELD_RUN_CLASSIFICATION_VALUE,
            provenance_class=ProvenanceClass.DERIVED,
            value=raw_value,
            method=METHOD_RUN_CLASSIFICATION,
        )
    return ProvenanceRecord(
        field=FIELD_RUN_CLASSIFICATION_VALUE,
        provenance_class=ProvenanceClass.UNAVAILABLE,
        reason=REASON_CLASSIFICATION_UNAVAILABLE,
    )


def _delivered_pr_urls_record(classification: Mapping[str, Any] | None) -> ProvenanceRecord:
    raw_urls = classification.get("delivered_pr_urls") if classification is not None else None
    if isinstance(raw_urls, list) and not any(not isinstance(url, str) for url in raw_urls):
        return ProvenanceRecord(
            field=FIELD_DELIVERED_PR_URLS,
            provenance_class=ProvenanceClass.REPORTED,
            value=list(raw_urls),
            author=AUTHOR_AGENT,
        )
    return ProvenanceRecord(
        field=FIELD_DELIVERED_PR_URLS,
        provenance_class=ProvenanceClass.UNAVAILABLE,
        reason=REASON_DELIVERED_PRS_UNAVAILABLE,
    )


def _cost_display(value: Any) -> str | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (Decimal, int, float)):
        return str(value)
    if isinstance(value, str):
        stripped = value.strip()
        return stripped or None
    return None


def _total_cost_record(run: Any) -> ProvenanceRecord:
    cost = _cost_display(getattr(run, "total_cost_usd", None))
    if cost is not None:
        return ProvenanceRecord(
            field=FIELD_TOTAL_COST_USD,
            provenance_class=ProvenanceClass.DERIVED,
            value=cost,
            method=METHOD_TOTAL_COST_USD,
        )
    return ProvenanceRecord(
        field=FIELD_TOTAL_COST_USD,
        provenance_class=ProvenanceClass.UNAVAILABLE,
        reason=REASON_TOTAL_COST_UNAVAILABLE,
    )


def build_run_field_provenance(run: Any) -> list[ProvenanceRecord]:
    """Return the run's per-field provenance table in a stable order.

    Each record's class is never inferred from another: observed facts carry a
    value only, derived facts carry their method, reported facts carry their
    author and unavailable facts carry only their reason.
    """
    classification = _classification(run)
    return [
        _status_record(run),
        _classification_value_record(classification),
        _delivered_pr_urls_record(classification),
        _total_cost_record(run),
    ]


def serialize_run_field_provenance(run: Any) -> list[dict[str, Any]]:
    """Serialise the per-field table to JSON-safe records for signed artefacts."""
    return [record.model_dump(mode="json") for record in build_run_field_provenance(run)]
