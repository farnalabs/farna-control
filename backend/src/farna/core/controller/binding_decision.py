"""Capability-driven binding decisions for the reference-stack core controller."""

from __future__ import annotations

from collections.abc import Iterable

from farna.core.capability_manifest import contract_versions_compatible
from farna.ports import (
    DELTA_REASON_NOT_DECLARED,
    DELTA_REASON_NOT_OBSERVED,
    DELTA_REASON_PROBE_FAILED,
    REFUSAL_CONTRACT_VERSION_MISMATCH,
    REFUSAL_MISSING_REQUIRED_CAPABILITY,
    REFUSAL_PORT_MISMATCH,
    REFUSAL_PROBE_FAILED,
    REFUSAL_UNDECLARED_CAPABILITY,
    BindingDecision,
    CapabilityDelta,
    CapabilityManifest,
    CapabilityProbeResult,
)


def decide_binding(
    manifest: CapabilityManifest,
    probe: CapabilityProbeResult,
    *,
    required_capabilities: Iterable[str] = (),
    optional_capabilities: Iterable[str] = (),
) -> BindingDecision:
    """Decide binding eligibility from the manifest and probe result only.

    Required capabilities absent from the effective set fail closed. Optional
    capabilities absent from the effective set are recorded as named deltas.
    The decision never reads adapter identity.
    """
    required = frozenset(required_capabilities)
    optional = frozenset(optional_capabilities) - required
    declared = frozenset(manifest.supported_capabilities)
    observed = frozenset(probe.observed_capabilities) if probe.succeeded else frozenset()
    effective = declared & observed if probe.succeeded else frozenset()
    undeclared = observed - declared
    missing_required = tuple(sorted(required - effective))
    deltas = tuple(
        CapabilityDelta(
            port=manifest.port,
            capability=capability,
            required=False,
            reason=_delta_reason(capability, declared, probe.succeeded),
            effect=f"Optional capability '{capability}' is absent; the run continues without it.",
        )
        for capability in sorted(optional - effective)
    )
    refusal_code = _refusal_code(
        manifest=manifest,
        probe=probe,
        undeclared=undeclared,
        missing_required=missing_required,
    )
    return BindingDecision(
        port=manifest.port,
        eligible=refusal_code is None,
        refusal_code=refusal_code,
        missing_required=missing_required,
        capability_deltas=deltas,
        available_capabilities=effective,
    )


def _delta_reason(capability: str, declared: frozenset[str], probe_succeeded: bool) -> str:
    if not probe_succeeded:
        return DELTA_REASON_PROBE_FAILED
    if capability not in declared:
        return DELTA_REASON_NOT_DECLARED
    return DELTA_REASON_NOT_OBSERVED


def _refusal_code(
    *,
    manifest: CapabilityManifest,
    probe: CapabilityProbeResult,
    undeclared: frozenset[str],
    missing_required: tuple[str, ...],
) -> str | None:
    if manifest.port != probe.port:
        return REFUSAL_PORT_MISMATCH
    if not contract_versions_compatible(manifest.contract_version, probe.contract_version):
        return REFUSAL_CONTRACT_VERSION_MISMATCH
    if not probe.succeeded:
        return REFUSAL_PROBE_FAILED
    if undeclared:
        return REFUSAL_UNDECLARED_CAPABILITY
    if missing_required:
        return REFUSAL_MISSING_REQUIRED_CAPABILITY
    return None
