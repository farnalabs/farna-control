"""Neutral capability-driven binding decision shared by the core controller and the snapshot mint.

The decision reads only capability manifests, probe results and declared
degraded modes. It never reads adapter identity. The core controller re-exports
this single implementation as ``farna.core.controller.decide_binding``; the
run-binding snapshot builder imports it here so the DB run-creation seam
(which imports the snapshot package) stays free of core imports.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from farna.port_contracts import contract_versions_compatible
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
    capabilities absent from the effective set are recorded as named deltas with
    the declared degraded-mode reason and effect when the manifest declares one,
    otherwise a computed absence reason and generic effect. The decision never
    reads adapter identity.
    """
    required = frozenset(required_capabilities)
    optional = frozenset(optional_capabilities) - required
    declared = frozenset(manifest.supported_capabilities)
    observed = frozenset(probe.observed_capabilities) if probe.succeeded else frozenset()
    effective = declared & observed if probe.succeeded else frozenset()
    undeclared = observed - declared
    missing_required = tuple(sorted(required - effective))
    declared_modes = _declared_modes(manifest)
    deltas = tuple(
        CapabilityDelta(
            port=manifest.port,
            capability=capability,
            required=False,
            reason=reason,
            effect=effect,
        )
        for capability in sorted(optional - effective)
        for reason, effect in (_delta_reason_and_effect(capability, declared, probe.succeeded, declared_modes),)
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


def _declared_modes(manifest: CapabilityManifest) -> dict[str, tuple[str, str]]:
    """Collect declared degraded-mode reason/effect pairs keyed by capability."""
    modes: dict[str, tuple[str, str]] = {}
    raw_modes: Any = getattr(manifest, "degraded_modes", ())
    if not isinstance(raw_modes, Iterable) or isinstance(raw_modes, str | bytes):
        return modes
    for mode in raw_modes:
        if isinstance(mode, Mapping):
            capability = mode.get("capability")
            reason = mode.get("reason")
            effect = mode.get("effect")
        else:
            capability = getattr(mode, "capability", None)
            reason = getattr(mode, "reason", None)
            effect = getattr(mode, "effect", None)
        if isinstance(capability, str) and capability.strip() and isinstance(reason, str) and reason.strip() and isinstance(effect, str) and effect.strip():
            modes[capability] = (reason, effect)
    return modes


def _delta_reason_and_effect(
    capability: str,
    declared: frozenset[str],
    probe_succeeded: bool,
    declared_modes: Mapping[str, tuple[str, str]],
) -> tuple[str, str]:
    declared_mode = declared_modes.get(capability)
    generic_effect = f"Optional capability '{capability}' is absent; the run continues without it."
    if not probe_succeeded:
        return DELTA_REASON_PROBE_FAILED, (declared_mode[1] if declared_mode is not None else generic_effect)
    if capability not in declared:
        if declared_mode is not None:
            return declared_mode
        return DELTA_REASON_NOT_DECLARED, generic_effect
    return DELTA_REASON_NOT_OBSERVED, generic_effect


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


__all__ = ["decide_binding"]
