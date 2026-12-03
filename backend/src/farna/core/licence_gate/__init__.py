"""Deterministic licence and dependency gate (FAR-2935).

Public surface:

* :mod:`farna.core.licence_gate.policy` — the versioned licence/severity policy.
* :mod:`farna.core.licence_gate.scanner` — offline manifest/lockfile scanning.
* :mod:`farna.core.licence_gate.verdict` — the pure, reproducible verdict.
* :mod:`farna.core.licence_gate.baseline` — baseline capture, waivers, verdict
  persistence and the gate runner.
* :mod:`farna.core.licence_gate.content` — the library entry's seeded content.
"""

from farna.core.licence_gate.baseline import (
    BaselineError,
    BaselineNotAcceptedError,
    BaselineOwnerError,
    add_waiver,
    baseline_output_section,
    build_baseline_specs,
    capture_baseline,
    load_waiver_views,
    record_verdict,
    run_gate,
)
from farna.core.licence_gate.content import (
    AGENT,
    AGENT_SLUG,
    COLLECTION,
    COLLECTION_SLUG,
    INSTALL_CONFIG_KEY,
    MANIFEST_INPUT_KEY,
    PIPELINE,
    PIPELINE_SLUG,
    VERDICT_INPUT_KEY,
    VERDICT_SCHEMA,
    entry_declares_licence_gate_baseline,
)
from farna.core.licence_gate.errors import (
    LicenceGateBlockedError,
    LicenceGateConfigurationError,
    LicenceGateError,
)
from farna.core.licence_gate.policy import (
    DEFAULT_FORBIDDEN_LICENCES,
    SEVERITY_CRITICAL,
    SEVERITY_HIGH,
    SEVERITY_LOW,
    SEVERITY_MEDIUM,
    LicencePolicy,
    default_policy,
    licence_alternatives,
    normalise_licence,
    policy_summary,
)
from farna.core.licence_gate.scanner import (
    Dependency,
    ManifestParseError,
    collect_dependencies,
    manifest_fingerprint,
    parse_manifest,
)
from farna.core.licence_gate.verdict import (
    KIND_BASELINE,
    KIND_WAIVER,
    Finding,
    GateVerdict,
    WaiverView,
    evaluate,
    finding_key,
)

__all__ = [
    "AGENT",
    "AGENT_SLUG",
    "COLLECTION",
    "COLLECTION_SLUG",
    "DEFAULT_FORBIDDEN_LICENCES",
    "INSTALL_CONFIG_KEY",
    "KIND_BASELINE",
    "KIND_WAIVER",
    "MANIFEST_INPUT_KEY",
    "PIPELINE",
    "PIPELINE_SLUG",
    "SEVERITY_CRITICAL",
    "SEVERITY_HIGH",
    "SEVERITY_LOW",
    "SEVERITY_MEDIUM",
    "VERDICT_INPUT_KEY",
    "VERDICT_SCHEMA",
    "BaselineError",
    "BaselineNotAcceptedError",
    "BaselineOwnerError",
    "Dependency",
    "Finding",
    "GateVerdict",
    "LicenceGateBlockedError",
    "LicenceGateConfigurationError",
    "LicenceGateError",
    "LicencePolicy",
    "ManifestParseError",
    "WaiverView",
    "add_waiver",
    "baseline_output_section",
    "build_baseline_specs",
    "capture_baseline",
    "collect_dependencies",
    "default_policy",
    "entry_declares_licence_gate_baseline",
    "evaluate",
    "finding_key",
    "licence_alternatives",
    "load_waiver_views",
    "manifest_fingerprint",
    "normalise_licence",
    "parse_manifest",
    "policy_summary",
    "record_verdict",
    "run_gate",
]
