"""Per-run governance posture, composed at read time.

The posture record describes the governance stance a run launched under: the
frozen configuration pins, the frozen credential grant and connector scope, the
egress posture established for the frozen environment profile, and the target
authorisation fact. It is **composed at read time** from records the run read
contract already carries — the serialized snapshot-pin provenance
(``agent_provenance``) and the rendered immutable binding snapshot — with no
new table, no write path and no migration.

Every fact is its own ``ProvenanceRecord`` (observed / derived with a named
method / reported with an author / unavailable with a reason): no aggregate
projection collapses a class, and a filter compares the per-field typed values
directly. The record is the single composer every surface reads through (run
detail, MCP run status and the signed evidence-pack run record).

Named sources that do not exist on this release stay honest:

* ADR 055 records provenance of agent-reported facts and defines no
  ``authorized_targets`` run-fact, so ``requested_target`` is ``unavailable``
  rather than invented.
* Node-start conformance re-validation writes run-scoped audit events
  (``guardrail.conformance_blocked_midrun`` /
  ``guardrail.conformance_warned_midrun``) and records no outcome on the
  run-record read contract, so that field is ``unavailable``.
* The run-level connector fetch scope computed at run start is not persisted;
  the frozen binding snapshot's agent grants and bound connector surfaces are
  the available per-fact evidence, exposed under ``credential_scope`` and
  ``run_scope``.
* The frozen environment profile's network policy and runtime tier drive the
  ``egress_posture`` resolution through the canonical FAR-1690 typed resolver,
  with the same Docker mediation decision the dispatch path uses; node-level
  egress overrides live in the snapshot graph, not in the binding snapshot, and
  the value states that scope explicitly. A misconfigured mediation mode or
  mediated-network name is recorded as a refusal rather than silently reading
  as unmediated.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Final

from pydantic import BaseModel, ConfigDict

from farna.core.capability_manifest.provenance import ProvenanceClass, ProvenanceRecord
from farna.core.connector_refs import connector_ref_type_id

__all__ = [
    "GOVERNANCE_POSTURE_SCHEMA_VERSION",
    "RunGovernancePosture",
    "build_governance_posture",
    "serialize_governance_posture",
]

GOVERNANCE_POSTURE_SCHEMA_VERSION: Final[str] = "1"

FIELD_REQUESTED_TARGET: Final[str] = "requested_target"
FIELD_CREDENTIAL_SCOPE: Final[str] = "credential_scope"
FIELD_RUN_SCOPE: Final[str] = "run_scope"
FIELD_LAUNCHED_CONFIG_VERIFICATION: Final[str] = "launched_config_verification"
FIELD_EGRESS_POSTURE: Final[str] = "egress_posture"
FIELD_NODE_START_CONFORMANCE_REVALIDATION: Final[str] = "node_start_conformance_revalidation"

METHOD_CREDENTIAL_SCOPE: Final[str] = "governance_posture.credential_scope.binding_snapshot"
METHOD_RUN_SCOPE: Final[str] = "governance_posture.run_scope.binding_snapshot"
METHOD_LAUNCHED_CONFIG_VERIFICATION: Final[str] = "governance_posture.launched_config_verification.snapshot_pins_and_binding_snapshot"
METHOD_EGRESS_POSTURE: Final[str] = "governance_posture.egress_posture.frozen_environment_profile"

REASON_AUTHORIZED_TARGETS_ABSENT: Final[str] = "ADR 055 records provenance of agent-reported facts and defines no authorized_targets run-fact so requested_target is not recorded"
REASON_POSTURE_READ_FAILED: Final[str] = "The run's frozen snapshot records could not be read for this governance posture."
REASON_POSTURE_NOT_SUPPLIED: Final[str] = "No governance posture was supplied for this response."
REASON_CONFORMANCE_NOT_RECORDED: Final[str] = "Node-start conformance re-validation writes run-scoped guardrail.conformance_blocked_midrun and guardrail.conformance_warned_midrun audit events and records no outcome on the run-record read contract."
REASON_NO_SNAPSHOT_FOR_SCOPE: Final[str] = "No minted binding snapshot records the run's frozen credential scope."
REASON_MALFORMED_SNAPSHOT_FOR_SCOPE: Final[str] = "The run's binding snapshot carries no readable slot list for its frozen credential scope."
REASON_NO_EXECUTION_CONFIG: Final[str] = "The run's binding snapshot carries no readable execution_environment binding configuration for its frozen credential scope."
REASON_MALFORMED_CREDENTIAL_SURFACES: Final[str] = "The run's binding snapshot carries a malformed credential surface list."
REASON_NO_LAUNCHED_CONFIG_SOURCE: Final[str] = "No snapshot pins or minted binding snapshot were recorded for this run so the launched configuration cannot be verified."
REASON_NO_EGRESS_PROFILE: Final[str] = "The run's binding snapshot carries no frozen environment profile for an egress posture."
REASON_MALFORMED_EGRESS_PROFILE: Final[str] = "The run's binding snapshot carries a malformed frozen environment profile network policy for an egress posture."
REASON_NO_SNAPSHOT_FOR_EGRESS: Final[str] = "No minted binding snapshot records the run's frozen environment profile for an egress posture."
REASON_MALFORMED_SNAPSHOT_FOR_EGRESS: Final[str] = "The run's binding snapshot carries no readable slot list for an egress posture."
REASON_NO_EXECUTION_CONFIG_FOR_EGRESS: Final[str] = "The run's binding snapshot carries no readable execution_environment binding configuration for an egress posture."
REASON_NO_FROZEN_EGRESS_MEDIATION: Final[str] = "The run's binding snapshot carries no frozen egress mediation decision for an egress posture."
REASON_MALFORMED_EGRESS_MEDIATION: Final[str] = "The run's binding snapshot carries a malformed frozen egress mediation decision for an egress posture."

VERIFICATION_STATE_CONSISTENT: Final[str] = "consistent"
VERIFICATION_STATE_MISMATCH: Final[str] = "mismatch"
VERIFICATION_STATE_UNVERIFIABLE: Final[str] = "unverifiable"

_SCOPE_SOURCE_BINDING_SNAPSHOT: Final[str] = "binding_snapshot.execution_environment"
_EGRESS_SCOPE: Final[str] = "frozen_environment_profile_default"

_EXECUTION_ENVIRONMENT_SLOT: Final[str] = "execution_environment"
_SLOT_MISSING_NO_SNAPSHOT: Final[str] = "no_snapshot"
_SLOT_MISSING_MALFORMED_SNAPSHOT: Final[str] = "malformed_snapshot"
_SLOT_MISSING_NO_EXECUTION_CONFIG: Final[str] = "no_execution_config"


class RunGovernancePosture(BaseModel):
    """The per-field provenance-typed governance posture of one run."""

    model_config = ConfigDict(extra="forbid")

    schema_version: str = GOVERNANCE_POSTURE_SCHEMA_VERSION
    run_id: str | None = None
    requested_target: ProvenanceRecord
    credential_scope: ProvenanceRecord
    run_scope: ProvenanceRecord
    launched_config_verification: ProvenanceRecord
    egress_posture: ProvenanceRecord
    node_start_conformance_revalidation: ProvenanceRecord


def _str_or_none(value: Any) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def _id_text(value: Any) -> str | None:
    if isinstance(value, uuid.UUID):
        return str(value)
    return _str_or_none(value)


def _unavailable(field: str, reason: str) -> ProvenanceRecord:
    return ProvenanceRecord(field=field, provenance_class=ProvenanceClass.UNAVAILABLE, reason=reason)


def _derived(field: str, value: dict[str, Any], method: str) -> ProvenanceRecord:
    return ProvenanceRecord(field=field, provenance_class=ProvenanceClass.DERIVED, value=value, method=method)


def _normalise_agent_provenance(value: Any) -> Mapping[str, Any] | None:
    if isinstance(value, BaseModel):
        value = value.model_dump(mode="json")
    return value if isinstance(value, Mapping) else None


def _pin_entries(agent_provenance: Mapping[str, Any] | None) -> tuple[list[Mapping[str, Any]], bool]:
    if agent_provenance is None:
        return [], False
    raw = agent_provenance.get("pins")
    if not isinstance(raw, list):
        return [], False
    entries = [entry for entry in raw if isinstance(entry, Mapping)]
    required = ("node_id", "agent_id", "agent_version_id")
    malformed = len(entries) != len(raw) or any(any(_str_or_none(entry.get(key)) is None for key in required) for entry in entries)
    return entries, malformed


def _pin_value(entry: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "node_id": _str_or_none(entry.get("node_id")),
        "agent_id": _str_or_none(entry.get("agent_id")),
        "agent_version_id": _str_or_none(entry.get("agent_version_id")),
        "resolved_digest": _str_or_none(entry.get("resolved_digest")),
        "bundle_digest": _str_or_none(entry.get("bundle_digest")),
        "environment_profile_id": _str_or_none(entry.get("environment_profile_id")),
        "environment_profile_scope_source": _str_or_none(entry.get("environment_profile_scope_source")),
        "environment_profile_runtime_digest": _str_or_none(entry.get("environment_profile_runtime_digest")),
    }


def _execution_binding_config(binding_snapshot: Any) -> tuple[Mapping[str, Any] | None, str]:
    if not isinstance(binding_snapshot, Mapping):
        return None, _SLOT_MISSING_NO_SNAPSHOT
    slots = binding_snapshot.get("slots")
    if not isinstance(slots, list):
        return None, _SLOT_MISSING_MALFORMED_SNAPSHOT
    for slot in slots:
        if isinstance(slot, Mapping) and slot.get("slot") == _EXECUTION_ENVIRONMENT_SLOT:
            config = slot.get("binding_config")
            if isinstance(config, Mapping):
                return config, ""
            return None, _SLOT_MISSING_NO_EXECUTION_CONFIG
    return None, _SLOT_MISSING_NO_EXECUTION_CONFIG


def _scope_missing_reason(code: str) -> str:
    if code == _SLOT_MISSING_NO_SNAPSHOT:
        return REASON_NO_SNAPSHOT_FOR_SCOPE
    if code == _SLOT_MISSING_MALFORMED_SNAPSHOT:
        return REASON_MALFORMED_SNAPSHOT_FOR_SCOPE
    return REASON_NO_EXECUTION_CONFIG


def _egress_missing_reason(code: str) -> str:
    if code == _SLOT_MISSING_NO_SNAPSHOT:
        return REASON_NO_SNAPSHOT_FOR_EGRESS
    if code == _SLOT_MISSING_MALFORMED_SNAPSHOT:
        return REASON_MALFORMED_SNAPSHOT_FOR_EGRESS
    return REASON_NO_EXECUTION_CONFIG_FOR_EGRESS


def _valid_connector_ref(ref: Any) -> bool:
    if isinstance(ref, str):
        return bool(ref.strip())
    if isinstance(ref, Mapping):
        selected = next((ref.get(key) for key in ("connector_type_id", "connector_type", "type") if ref.get(key)), None)
        return isinstance(selected, str) and bool(selected.strip())
    return False


def _valid_agent_surface_entry(entry: Mapping[str, Any]) -> bool:
    if _str_or_none(entry.get("agent_id")) is None or not isinstance(entry.get("present"), bool):
        return False
    if entry["present"] is False:
        return True
    if not isinstance(entry.get("registry_gated"), bool):
        return False
    raw_refs = entry.get("connector_type_refs")
    if not isinstance(raw_refs, (list, tuple)):
        return False
    return not any(not _valid_connector_ref(ref) for ref in raw_refs)


def _valid_connector_surface_entry(entry: Mapping[str, Any]) -> bool:
    if _str_or_none(entry.get("connector_instance_id")) is None or not isinstance(entry.get("present"), bool):
        return False
    if entry["present"] is False:
        return True
    if _str_or_none(entry.get("status")) is None or _str_or_none(entry.get("connector_type_id")) is None:
        return False
    if "allowed_operations" not in entry:
        return False
    _allowed_operations, allowed_ok = _allowed_operations_value(entry.get("allowed_operations"))
    return allowed_ok


def _raw_surface_entries(
    config: Mapping[str, Any],
    key: str,
    validator: Callable[[Mapping[str, Any]], bool],
) -> list[Mapping[str, Any]] | None:
    raw = config.get(key)
    if not isinstance(raw, list):
        return None
    if any(not isinstance(entry, Mapping) or not validator(entry) for entry in raw):
        return None
    return list(raw)


def _agent_scope_entry(entry: Mapping[str, Any]) -> dict[str, Any]:
    present = entry.get("present") is True
    registry_gated = entry.get("registry_gated") is True
    raw_refs = entry.get("connector_type_refs")
    refs = raw_refs if isinstance(raw_refs, (list, tuple)) else []
    granted = sorted({connector_ref_type_id(ref) for ref in refs}) if present and not registry_gated else []
    return {
        "agent_id": _str_or_none(entry.get("agent_id")),
        "present": present,
        "registry_gated": registry_gated,
        "granted_connector_types": granted,
    }


def _allowed_operations_value(raw: Any) -> tuple[list[str] | str | None, bool]:
    if isinstance(raw, str):
        return raw, True
    if isinstance(raw, list):
        if any(not isinstance(entry, str) for entry in raw):
            return None, False
        return list(raw), True
    if raw is None:
        return None, True
    return None, False


def _connector_scope_entry(entry: Mapping[str, Any]) -> dict[str, Any]:
    allowed_operations = _allowed_operations_value(entry.get("allowed_operations"))[0]
    return {
        "connector_instance_id": _str_or_none(entry.get("connector_instance_id")),
        "present": entry.get("present") is True,
        "status": _str_or_none(entry.get("status")),
        "connector_type_id": _str_or_none(entry.get("connector_type_id")),
        "allowed_operations": allowed_operations,
    }


def _normalised_surfaces(
    agents_raw: list[Mapping[str, Any]],
    connectors_raw: list[Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    agents = sorted((_agent_scope_entry(entry) for entry in agents_raw), key=lambda item: (item["agent_id"] or "", item["present"]))
    connectors = [_connector_scope_entry(entry) for entry in connectors_raw]
    connectors.sort(key=lambda item: (item["connector_instance_id"] or "", item["connector_type_id"] or ""))
    return agents, connectors


def _agent_presence(agents_raw: list[Mapping[str, Any]]) -> dict[str, bool]:
    presence: dict[str, bool] = {}
    for entry in agents_raw:
        presence[str(entry.get("agent_id"))] = entry.get("present") is True
    return presence


@dataclass(frozen=True)
class _ParsedBindingSnapshot:
    raw: Mapping[str, Any] | None
    snapshot_provided: bool
    config: Mapping[str, Any] | None
    missing_code: str
    surfaces: tuple[list[dict[str, Any]], list[dict[str, Any]]] | None
    profile: Mapping[str, Any] | None
    provider_type: str | None
    network_policy: str | None
    egress_profile_malformed: bool
    runtime_tier: str | None
    agent_presence: dict[str, bool] | None
    egress_mediation: Mapping[str, Any] | None
    egress_mediation_malformed: bool


def _parse_environment_profile(config: Mapping[str, Any]) -> tuple[Mapping[str, Any] | None, str | None, str | None, bool]:
    raw_profile = config.get("environment_profile")
    if not isinstance(raw_profile, Mapping):
        return None, None, None, raw_profile is not None
    provider_type = _str_or_none(raw_profile.get("provider_type"))
    raw_network_policy = raw_profile.get("network_policy")
    if isinstance(raw_network_policy, str) and raw_network_policy.strip():
        return raw_profile, provider_type, raw_network_policy, False
    return raw_profile, provider_type, None, True


def _parse_binding_snapshot(binding_snapshot: Any) -> _ParsedBindingSnapshot:
    snapshot_provided = binding_snapshot is not None
    raw = binding_snapshot if isinstance(binding_snapshot, Mapping) else None
    if snapshot_provided and raw is None:
        config: Mapping[str, Any] | None = None
        missing_code = _SLOT_MISSING_MALFORMED_SNAPSHOT
    else:
        config, missing_code = _execution_binding_config(raw)
    if config is None:
        return _ParsedBindingSnapshot(
            raw=raw,
            snapshot_provided=snapshot_provided,
            config=None,
            missing_code=missing_code,
            surfaces=None,
            profile=None,
            provider_type=None,
            network_policy=None,
            egress_profile_malformed=False,
            runtime_tier=None,
            agent_presence=None,
            egress_mediation=None,
            egress_mediation_malformed=False,
        )
    agents_raw = _raw_surface_entries(config, "conformance_agents", _valid_agent_surface_entry)
    connectors_raw = _raw_surface_entries(config, "conformance_connectors", _valid_connector_surface_entry)
    surfaces = _normalised_surfaces(agents_raw, connectors_raw) if agents_raw is not None and connectors_raw is not None else None
    profile, provider_type, network_policy, egress_profile_malformed = _parse_environment_profile(config)
    egress_mediation_raw = config.get("egress_mediation")
    egress_mediation = egress_mediation_raw if isinstance(egress_mediation_raw, Mapping) else None
    egress_mediation_malformed = egress_mediation_raw is not None and not isinstance(egress_mediation_raw, Mapping)
    return _ParsedBindingSnapshot(
        raw=raw,
        snapshot_provided=snapshot_provided,
        config=config,
        missing_code=missing_code,
        surfaces=surfaces,
        profile=profile,
        provider_type=provider_type,
        network_policy=network_policy,
        egress_profile_malformed=egress_profile_malformed,
        runtime_tier=_runtime_tier(provider_type),
        agent_presence=_agent_presence(agents_raw) if agents_raw is not None else None,
        egress_mediation=egress_mediation,
        egress_mediation_malformed=egress_mediation_malformed,
    )


def _credential_scope_record(parsed: _ParsedBindingSnapshot) -> ProvenanceRecord:
    if parsed.config is None:
        return _unavailable(FIELD_CREDENTIAL_SCOPE, _scope_missing_reason(parsed.missing_code))
    if parsed.surfaces is None:
        return _unavailable(FIELD_CREDENTIAL_SCOPE, REASON_MALFORMED_CREDENTIAL_SURFACES)
    agents, connectors = parsed.surfaces
    value = {
        "scope_source": _SCOPE_SOURCE_BINDING_SNAPSHOT,
        "runtime_tier": parsed.runtime_tier,
        "agents": agents,
        "connectors": connectors,
    }
    return _derived(FIELD_CREDENTIAL_SCOPE, value, METHOD_CREDENTIAL_SCOPE)


def _run_scope_record(parsed: _ParsedBindingSnapshot) -> ProvenanceRecord:
    if parsed.config is None:
        return _unavailable(FIELD_RUN_SCOPE, _scope_missing_reason(parsed.missing_code))
    if parsed.surfaces is None:
        return _unavailable(FIELD_RUN_SCOPE, REASON_MALFORMED_CREDENTIAL_SURFACES)
    agents, connectors = parsed.surfaces
    granted: set[str] = set()
    gated: set[str] = set()
    for agent in agents:
        granted.update(agent["granted_connector_types"])
        agent_id = agent["agent_id"]
        if agent["registry_gated"] and agent_id:
            gated.add(agent_id)
    bound = sorted({connector["connector_instance_id"] for connector in connectors if connector["connector_instance_id"] and connector["present"]})
    value = {
        "scope_source": _SCOPE_SOURCE_BINDING_SNAPSHOT,
        "granted_connector_types": sorted(granted),
        "bound_connector_instance_ids": bound,
        "registry_gated_agent_ids": sorted(gated),
    }
    return _derived(FIELD_RUN_SCOPE, value, METHOD_RUN_SCOPE)


def _snapshot_identity_value(binding_snapshot: Mapping[str, Any] | None) -> dict[str, str | None] | None:
    if binding_snapshot is None:
        return None
    identity = binding_snapshot.get("snapshot_identity")
    if not isinstance(identity, Mapping):
        return None
    return {
        "run_id": _str_or_none(identity.get("run_id")),
        "minted_at": _str_or_none(identity.get("minted_at")),
    }


def _run_id_matches_snapshot(run: Any, identity: Mapping[str, str | None] | None) -> bool | None:
    run_id = _id_text(getattr(run, "id", None))
    identity_run_id = identity.get("run_id") if identity is not None else None
    if run_id is None or identity_run_id is None:
        return None
    return run_id == identity_run_id


def _agent_presence_checks(
    presence: Mapping[str, bool] | None,
    pins: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], bool | None]:
    if presence is None or not pins:
        return [], None
    checks = [{"agent_id": pin["agent_id"], "present": presence.get(pin["agent_id"], False)} for pin in pins if pin["agent_id"] is not None]
    if not checks:
        return checks, None
    return checks, all(check["present"] is True for check in checks)


def _launched_config_verification_record(
    run: Any,
    agent_provenance: Mapping[str, Any] | None,
    parsed: _ParsedBindingSnapshot,
    agent_pins_malformed: bool,
) -> ProvenanceRecord:
    pin_entries, pins_malformed = _pin_entries(agent_provenance)
    pins_malformed = pins_malformed or agent_pins_malformed
    pins = [_pin_value(entry) for entry in pin_entries]
    identity = _snapshot_identity_value(parsed.raw)
    if not pins and not parsed.snapshot_provided and not pins_malformed:
        return _unavailable(FIELD_LAUNCHED_CONFIG_VERIFICATION, REASON_NO_LAUNCHED_CONFIG_SOURCE)

    run_matches = _run_id_matches_snapshot(run, identity)
    agent_checks, every_agent_present = _agent_presence_checks(parsed.agent_presence, pins)

    checks = {
        "binding_snapshot_run_matches": run_matches,
        "pinned_agents_in_frozen_surface": agent_checks,
        "every_pinned_agent_in_frozen_surface": every_agent_present,
    }
    state = _verification_state(
        pins_present=bool(pins),
        pins_malformed=pins_malformed,
        binding_snapshot_present=parsed.snapshot_provided,
        binding_malformed=parsed.config is None or parsed.surfaces is None or parsed.profile is None or parsed.egress_profile_malformed,
        checks=checks,
    )
    value = {
        "verification_state": state,
        "snapshot_pins": pins,
        "binding_snapshot_identity": identity,
        "checks": checks,
    }
    return _derived(FIELD_LAUNCHED_CONFIG_VERIFICATION, value, METHOD_LAUNCHED_CONFIG_VERIFICATION)


def _verification_state(
    *,
    pins_present: bool,
    pins_malformed: bool,
    binding_snapshot_present: bool,
    binding_malformed: bool,
    checks: Mapping[str, Any],
) -> str:
    if not pins_present or pins_malformed or not binding_snapshot_present or binding_malformed:
        return VERIFICATION_STATE_UNVERIFIABLE
    run_matches = checks["binding_snapshot_run_matches"]
    every_agent_present = checks["every_pinned_agent_in_frozen_surface"]
    if run_matches is False or every_agent_present is False:
        return VERIFICATION_STATE_MISMATCH
    if run_matches is True and every_agent_present is True:
        return VERIFICATION_STATE_CONSISTENT
    return VERIFICATION_STATE_UNVERIFIABLE


def _runtime_tier(provider_type: str | None) -> str | None:
    normalized = provider_type.strip().lower() if isinstance(provider_type, str) and provider_type.strip() else None
    if normalized is None:
        return None
    from farna.core.runtime_provider import egress_tier_for_provider_type

    return egress_tier_for_provider_type(normalized) or normalized


def _frozen_mediation_state(parsed: _ParsedBindingSnapshot) -> tuple[bool, str | None, str | None, bool, str | None, str | None]:
    """Return ``(ok, mode, network, mediated, error, reason)`` from the frozen decision."""
    if parsed.egress_mediation_malformed:
        return False, None, None, False, None, REASON_MALFORMED_EGRESS_MEDIATION
    if parsed.egress_mediation is None:
        return False, None, None, False, None, REASON_NO_FROZEN_EGRESS_MEDIATION
    raw_mode = parsed.egress_mediation.get("mode")
    raw_network = parsed.egress_mediation.get("network")
    if (raw_mode is not None and not isinstance(raw_mode, str)) or (raw_network is not None and not isinstance(raw_network, str)):
        return False, None, None, False, None, REASON_MALFORMED_EGRESS_MEDIATION
    mode = (raw_mode or "required").strip().lower()
    if mode not in {"required", "unmediated"}:
        return True, mode, None, False, "FARNA_CONTROL_EGRESS_MEDIATION must be 'required' or 'unmediated'", None
    if mode == "unmediated":
        return True, mode, None, False, None, None
    from farna.util import WorkspaceNetworkValidationError, validate_workspace_network

    try:
        network = validate_workspace_network(raw_network) or "farna-runner-mediated"
    except WorkspaceNetworkValidationError:
        return True, mode, None, False, "FARNA_CONTROL_EGRESS_MEDIATED_NETWORK is not a usable network name", None
    return True, mode, network, (parsed.runtime_tier or "unknown") == "docker", None, None


def _egress_posture_from_frozen(parsed: _ParsedBindingSnapshot) -> ProvenanceRecord:
    ok, mode, network, mediated, mediation_error, reason = _frozen_mediation_state(parsed)
    if not ok:
        return _unavailable(FIELD_EGRESS_POSTURE, reason or REASON_NO_FROZEN_EGRESS_MEDIATION)
    provider_type = parsed.provider_type
    network_policy = parsed.network_policy
    tier = parsed.runtime_tier or "unknown"
    from farna.core.pipeline_engine.egress import EgressPosture, EgressResolution, resolve_egress

    resolution = resolve_egress(
        node_egress_policy=None,
        node_egress_allowlist=None,
        profile_network_policy=network_policy,
        tier=tier,
        mediated=mediated,
    )
    if mediation_error is not None:
        resolution = EgressResolution(
            policy=resolution.policy,
            allowlist=resolution.allowlist,
            refusal=mediation_error,
            posture=EgressPosture.NONE,
        )
    value = {
        "scope": _EGRESS_SCOPE,
        "provider_type": provider_type,
        "runtime_tier": tier,
        "profile_network_policy": network_policy,
        "mediation_mode": mode,
        "mediated": mediated,
        "mediated_network": network,
        "mediation_error": mediation_error,
        "policy": resolution.policy,
        "posture": resolution.posture.value,
        "refusal": resolution.refusal,
        "node_egress_overrides_included": False,
    }
    return _derived(FIELD_EGRESS_POSTURE, value, METHOD_EGRESS_POSTURE)


def _egress_posture_record(parsed: _ParsedBindingSnapshot) -> ProvenanceRecord:
    if parsed.config is None:
        return _unavailable(FIELD_EGRESS_POSTURE, _egress_missing_reason(parsed.missing_code))
    if parsed.egress_profile_malformed:
        return _unavailable(FIELD_EGRESS_POSTURE, REASON_MALFORMED_EGRESS_PROFILE)
    if parsed.profile is None:
        return _unavailable(FIELD_EGRESS_POSTURE, REASON_NO_EGRESS_PROFILE)
    return _egress_posture_from_frozen(parsed)


def _unavailable_source_records(reason: str) -> dict[str, ProvenanceRecord]:
    return {
        "credential_scope": _unavailable(FIELD_CREDENTIAL_SCOPE, reason),
        "run_scope": _unavailable(FIELD_RUN_SCOPE, reason),
        "launched_config_verification": _unavailable(FIELD_LAUNCHED_CONFIG_VERIFICATION, reason),
        "egress_posture": _unavailable(FIELD_EGRESS_POSTURE, reason),
    }


def build_governance_posture(
    run: Any,
    *,
    agent_provenance: Any = None,
    binding_snapshot: Any = None,
    agent_pins_malformed: bool = False,
    source_unavailable_reason: str | None = None,
) -> RunGovernancePosture:
    """Compose one run's provenance-typed governance posture record.

    ``run`` is the Run row (or a stand-in exposing ``id``). ``agent_provenance``
    is the serialized ``RunAgentProvenance`` mapping (or the model itself);
    ``binding_snapshot`` is the rendered immutable binding snapshot mapping.
    ``agent_pins_malformed`` marks a frozen pin list that carried entries the
    serializer could not represent, so verification stays unverifiable.
    ``source_unavailable_reason`` marks a caller-side read failure or an
    unsupplied posture so the frozen-source fields stay unavailable with that
    reason instead of asserting the run has no records. Only frozen records are
    read — never a live configuration or credential row.
    """
    if source_unavailable_reason is not None:
        unavailable = _unavailable_source_records(source_unavailable_reason)
        return RunGovernancePosture(
            run_id=_id_text(getattr(run, "id", None)),
            requested_target=_unavailable(FIELD_REQUESTED_TARGET, REASON_AUTHORIZED_TARGETS_ABSENT),
            credential_scope=unavailable["credential_scope"],
            run_scope=unavailable["run_scope"],
            launched_config_verification=unavailable["launched_config_verification"],
            egress_posture=unavailable["egress_posture"],
            node_start_conformance_revalidation=_unavailable(FIELD_NODE_START_CONFORMANCE_REVALIDATION, REASON_CONFORMANCE_NOT_RECORDED),
        )
    provenance = _normalise_agent_provenance(agent_provenance)
    parsed = _parse_binding_snapshot(binding_snapshot)
    return RunGovernancePosture(
        run_id=_id_text(getattr(run, "id", None)),
        requested_target=_unavailable(FIELD_REQUESTED_TARGET, REASON_AUTHORIZED_TARGETS_ABSENT),
        credential_scope=_credential_scope_record(parsed),
        run_scope=_run_scope_record(parsed),
        launched_config_verification=_launched_config_verification_record(run, provenance, parsed, agent_pins_malformed),
        egress_posture=_egress_posture_record(parsed),
        node_start_conformance_revalidation=_unavailable(FIELD_NODE_START_CONFORMANCE_REVALIDATION, REASON_CONFORMANCE_NOT_RECORDED),
    )


def serialize_governance_posture(
    run: Any,
    *,
    agent_provenance: Any = None,
    binding_snapshot: Any = None,
    agent_pins_malformed: bool = False,
    source_unavailable_reason: str | None = None,
) -> dict[str, Any]:
    """Serialise the posture record to JSON-safe fields for API and signed artefacts."""
    return build_governance_posture(
        run,
        agent_provenance=agent_provenance,
        binding_snapshot=binding_snapshot,
        agent_pins_malformed=agent_pins_malformed,
        source_unavailable_reason=source_unavailable_reason,
    ).model_dump(mode="json")
