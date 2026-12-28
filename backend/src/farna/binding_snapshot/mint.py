"""Persistence and mint orchestration for immutable run binding snapshots."""

from __future__ import annotations

import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from farna.binding_snapshot.agent_components import pinned_agent_version_ids
from farna.binding_snapshot.build import build_slot_snapshots
from farna.binding_snapshot.schema import (
    BindingSnapshotMintRefusedError,
    SlotBindingSnapshot,
    validate_complete_slot_set,
)
from farna.catalogue_bundle_requirements import SlotCapabilityFacts, validate_catalogue_bundle_requirements
from farna.db.background import background_session
from farna.db.crud.agent_version import load_agent_versions
from farna.db.crud.workspace_rules import load_workspace_rules
from farna.db.models.agent import Agent
from farna.db.models.agent_runner_binding import AgentRunnerBinding
from farna.db.models.check import Check
from farna.db.models.collection_install import CollectionInstall
from farna.db.models.connector_instance import ConnectorInstance
from farna.db.models.environment_profile import EnvironmentProfile
from farna.db.models.model_backend import ModelBackend
from farna.db.models.pipeline_snapshot import PipelineSnapshot
from farna.db.models.run import Run
from farna.db.models.run_binding_snapshot import RunBindingSnapshot
from farna.reference_bindings import SOURCE_HOST_BINDING_IDENTIFIERS, TRACKER_BINDING_IDENTIFIERS
from farna.tracker_source_host_bindings import build_configured_source_host_binding, build_configured_tracker_binding


async def _select_run_slot_rows(session: AsyncSession, *, org_id: uuid.UUID, run_id: uuid.UUID) -> list[RunBindingSnapshot] | None:
    result = await session.execute(select(RunBindingSnapshot).join(Run, Run.id == RunBindingSnapshot.run_id).where(Run.id == run_id, Run.organisation_id == org_id).order_by(RunBindingSnapshot.slot.asc()))
    rows = result.scalars().all()
    if not isinstance(rows, list):
        return None
    return rows


def _variant_model_backend_ids(variant_config_snapshot: Any) -> list[str]:
    if not isinstance(variant_config_snapshot, Mapping):
        return []
    overrides = variant_config_snapshot.get("_run_overrides")
    if not isinstance(overrides, Mapping):
        return []
    # nosemgrep: python-duplicate-string-literal -- pre-existing duplicate literal; baseline span shifted by this change
    raw = overrides.get("model_backend_id")
    if isinstance(raw, str) and raw.strip():
        return [raw.strip()]
    return []


def _backend_id_candidates(  # NOSONAR S3776 - one candidate-id collection step over graph, pins and fallback chains
    graph_json: Any,
    model_backend_pins_json: Any,
    extra_model_backend_ids: tuple[str, ...] = (),
) -> list[str]:
    ids: set[str] = set()
    if isinstance(graph_json, Mapping):
        nodes = graph_json.get("nodes")
        if isinstance(nodes, list):
            for node in nodes:
                if isinstance(node, Mapping):
                    value = node.get("model_backend_id")
                    if isinstance(value, str) and value.strip():
                        ids.add(value.strip())
    if isinstance(model_backend_pins_json, list):
        for pin in model_backend_pins_json:
            if isinstance(pin, Mapping):
                value = pin.get("model_backend_id")
                if isinstance(value, str) and value.strip():
                    ids.add(value.strip())
    for value in extra_model_backend_ids:
        if isinstance(value, str) and value.strip():
            ids.add(value.strip())
    return sorted(ids)


async def _load_model_backend_lookup(  # NOSONAR S3776 - one model-backend lookup assembly step; each arm is a documented source
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    graph_json: Any,
    model_backend_pins_json: Any,
    extra_model_backend_ids: tuple[str, ...] = (),
) -> dict[str, dict[str, Any]]:
    candidates = _backend_id_candidates(graph_json, model_backend_pins_json, extra_model_backend_ids)
    pending: list[uuid.UUID] = []
    for raw in candidates:
        try:
            pending.append(uuid.UUID(raw))
        except (ValueError, AttributeError, TypeError):
            continue
    if not pending:
        return {}
    lookup: dict[str, dict[str, Any]] = {}
    visited: set[uuid.UUID] = set()
    while pending:
        batch = [backend_id for backend_id in pending if backend_id not in visited]
        pending = []
        if not batch:
            break
        visited.update(batch)
        result = await session.execute(
            select(ModelBackend).where(
                ModelBackend.id.in_(batch),
                ModelBackend.organisation_id == org_id,
                # nosemgrep: python-duplicate-string-literal -- pre-existing duplicate literal; baseline span shifted by this change
                ModelBackend.status == "active",
            )
        )
        rows = result.scalars().all()
        if not isinstance(rows, list):
            return lookup
        for row in rows:
            fallback_ids = getattr(row, "fallback_backend_ids", None)
            fallback_list = [str(value) for value in fallback_ids] if isinstance(fallback_ids, list | tuple) else None
            lookup[str(row.id)] = {
                "name": str(getattr(row, "name", "") or ""),
                "model_id": str(row.model_id),
                "provider": str(row.provider),
                "default_params": dict(row.default_params or {}),
                "fallback_backend_ids": fallback_list,
            }
            for fallback_id in fallback_list or []:
                try:
                    parsed = uuid.UUID(fallback_id)
                except (ValueError, AttributeError, TypeError):
                    continue
                if parsed not in visited:
                    pending.append(parsed)
    return lookup


def _collect_model_backend_ids(value: Any, found: set[str]) -> None:
    if isinstance(value, Mapping):
        for key, item in value.items():
            if isinstance(key, str) and key.endswith("model_backend_id") and isinstance(item, str) and item.strip():
                found.add(item.strip())
            else:
                _collect_model_backend_ids(item, found)
    elif isinstance(value, list | tuple):
        for item in value:
            _collect_model_backend_ids(item, found)


async def _load_check_model_backend_ids(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    pipeline_id: Any,
) -> tuple[str, ...]:
    if not isinstance(pipeline_id, uuid.UUID):
        return ()
    rows = (
        (
            await session.execute(
                select(Check.config_json).where(
                    Check.pipeline_id == pipeline_id,
                    Check.organisation_id == org_id,
                    Check.deleted_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )
    found: set[str] = set()
    for config in rows:
        _collect_model_backend_ids(config, found)
    return tuple(sorted(found))


async def _load_environment_profile(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    environment_profile_id: Any,
) -> EnvironmentProfile | None:
    if not isinstance(environment_profile_id, uuid.UUID):
        return None
    result = await session.execute(
        select(EnvironmentProfile).where(
            EnvironmentProfile.id == environment_profile_id,
            EnvironmentProfile.organisation_id == org_id,
            EnvironmentProfile.deleted_at.is_(None),
        )
    )
    return result.scalar_one_or_none()


def _graph_node_uuids(graph_json: Any, field: str) -> list[uuid.UUID]:
    ids: set[uuid.UUID] = set()
    if not isinstance(graph_json, Mapping):
        return []
    nodes = graph_json.get("nodes")
    if not isinstance(nodes, list):
        return []
    for node in nodes:
        if not isinstance(node, Mapping):
            continue
        raw = node.get(field)
        try:
            ids.add(uuid.UUID(str(raw)))
        except (ValueError, AttributeError, TypeError):
            continue
    return sorted(ids, key=str)


def _graph_connector_instance_uuids(graph_json: Any) -> list[uuid.UUID]:
    ids: set[uuid.UUID] = set()
    if not isinstance(graph_json, Mapping):
        return []
    nodes = graph_json.get("nodes")
    if not isinstance(nodes, list):
        return []
    for node in nodes:
        if not isinstance(node, Mapping):
            continue
        binding = node.get("connector_binding")
        if not isinstance(binding, Mapping):
            continue
        try:
            ids.add(uuid.UUID(str(binding.get("instance_id"))))
        except (ValueError, AttributeError, TypeError):
            continue
    return sorted(ids, key=str)


async def _load_conformance_agent_surfaces(  # NOSONAR S3776 - one conformance-agent surface assembly step
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    graph_json: Any,
) -> tuple[dict[str, Any], ...]:
    agent_ids = _graph_node_uuids(graph_json, "agent_id")
    if not agent_ids:
        return ()
    rows = (
        (
            await session.execute(
                select(Agent).where(
                    Agent.id.in_(agent_ids),
                    Agent.organisation_id == org_id,
                )
            )
        )
        .scalars()
        .all()
    )
    by_id = {str(row.id): row for row in rows}
    binding_rows = (
        (
            await session.execute(
                select(AgentRunnerBinding).where(
                    AgentRunnerBinding.agent_id.in_(agent_ids),
                    AgentRunnerBinding.organisation_id == org_id,
                )
            )
        )
        .scalars()
        .all()
    )
    bindings_by_agent: dict[str, list[dict[str, str]]] = {}
    for binding in binding_rows:
        bindings_by_agent.setdefault(str(binding.agent_id), []).append(
            {
                "target_env_var": str(binding.target_env_var),
                "source_field": str(binding.source_field),
                "model_backend_id": str(binding.model_backend_id),
            }
        )
    for entries in bindings_by_agent.values():
        entries.sort(key=lambda entry: (entry["target_env_var"], entry["source_field"], entry["model_backend_id"]))
    install_ids = {cid for agent_id in agent_ids if (row := by_id.get(str(agent_id))) is not None and (cid := getattr(row, "collection_install_id", None)) is not None}
    gated_installs: set[str] = set()
    if install_ids:
        install_rows = (
            (
                await session.execute(
                    select(CollectionInstall).where(
                        CollectionInstall.install_id.in_(install_ids),
                        CollectionInstall.organisation_id == org_id,
                        CollectionInstall.deleted_at.is_(None),
                    )
                )
            )
            .scalars()
            .all()
        )
        gated_installs = {str(row.install_id) for row in install_rows if row.registry_sourced and not row.agents_granted}
    surfaces: list[dict[str, Any]] = []
    for agent_id in agent_ids:
        row = by_id.get(str(agent_id))
        agent_bindings = bindings_by_agent.get(str(agent_id), [])
        if row is None:
            surfaces.append({"agent_id": str(agent_id), "present": False, "runner_bindings": agent_bindings})
            continue
        raw_caps = getattr(row, "required_environment_capabilities", None)
        raw_backend_id = getattr(row, "model_backend_id", None)
        raw_refs = getattr(row, "connector_type_refs", None)
        collection_install_id = getattr(row, "collection_install_id", None)
        catalogue_source = getattr(row, "catalogue_source", None)
        surface: dict[str, Any] = {
            "agent_id": str(agent_id),
            "present": True,
            "name": str(getattr(row, "name", "") or ""),
            "required_environment_capabilities": [str(value) for value in raw_caps] if isinstance(raw_caps, list | tuple) else [],
            "model_backend_id": str(raw_backend_id) if raw_backend_id is not None else None,
            "connector_type_refs": list(raw_refs) if isinstance(raw_refs, list | tuple) else [],
            "registry_gated": collection_install_id is not None and str(collection_install_id) in gated_installs,
            "runner_bindings": agent_bindings,
        }
        if isinstance(catalogue_source, Mapping):
            surface["catalogue_source"] = dict(catalogue_source)
        elif catalogue_source is not None:
            surface["catalogue_source"] = catalogue_source
        surfaces.append(surface)
    return tuple(surfaces)


async def _load_runner_binding_backend_surfaces(  # NOSONAR S3776 - one runner-binding backend surface assembly step
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    conformance_agents: tuple[dict[str, Any], ...],
) -> tuple[dict[str, Any], ...]:
    """Freeze the non-secret model-backend facts for every bound runner credential."""
    backend_ids: list[uuid.UUID] = []
    seen: set[str] = set()
    for entry in conformance_agents:
        raw_bindings = entry.get("runner_bindings")
        if not isinstance(raw_bindings, list):
            continue
        for binding in raw_bindings:
            if not isinstance(binding, Mapping):
                continue
            raw_id = binding.get("model_backend_id")
            if not isinstance(raw_id, str) or raw_id in seen:
                continue
            try:
                parsed = uuid.UUID(raw_id)
            except (ValueError, AttributeError, TypeError):
                continue
            seen.add(raw_id)
            backend_ids.append(parsed)
    if not backend_ids:
        return ()
    rows = (
        (
            await session.execute(
                select(ModelBackend).where(
                    ModelBackend.id.in_(backend_ids),
                    ModelBackend.organisation_id == org_id,
                )
            )
        )
        .scalars()
        .all()
    )
    surfaces: list[dict[str, Any]] = []
    for row in sorted(rows, key=lambda item: str(item.id)):
        fallback_ids = getattr(row, "fallback_backend_ids", None)
        surfaces.append(
            {
                "model_backend_id": str(row.id),
                "name": str(getattr(row, "name", "") or ""),
                "provider": str(row.provider),
                "model_id": str(row.model_id),
                "default_params": dict(row.default_params or {}),
                "fallback_backend_ids": [str(value) for value in fallback_ids] if isinstance(fallback_ids, list | tuple) else [],
            }
        )
    return tuple(surfaces)


async def _load_conformance_connector_surfaces(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    graph_json: Any,
) -> tuple[dict[str, Any], ...]:
    connector_ids = _graph_connector_instance_uuids(graph_json)
    if not connector_ids:
        return ()
    rows = (
        (
            await session.execute(
                select(ConnectorInstance).where(
                    ConnectorInstance.id.in_(connector_ids),
                    ConnectorInstance.organisation_id == org_id,
                    ConnectorInstance.deleted_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )
    by_id = {str(row.id): row for row in rows}
    surfaces: list[dict[str, Any]] = []
    for connector_id in connector_ids:
        row = by_id.get(str(connector_id))
        if row is None:
            surfaces.append({"connector_instance_id": str(connector_id), "present": False})
            continue
        raw_ops = getattr(row, "allowed_operations", None)
        if isinstance(raw_ops, list):
            allowed_operations: Any = list(raw_ops)
        elif raw_ops is None:
            allowed_operations = None
        else:
            allowed_operations = str(raw_ops)
        surfaces.append(
            {
                "connector_instance_id": str(connector_id),
                "present": True,
                "status": str(getattr(row, "status", "active") or "active"),
                # nosemgrep: python-duplicate-string-literal -- pre-existing duplicate literal; baseline span shifted by this change
                "connector_type_id": getattr(row, "connector_type_id", None),
                "allowed_operations": allowed_operations,
                "visibility": str(getattr(row, "visibility", "org") or "org"),
            }
        )
    return tuple(surfaces)


def _configured_connector_type_ids(
    connector_type_id: str | None,
    connector_type_ids: tuple[str, ...] | list[str] | None,
) -> frozenset[str]:
    if connector_type_ids is not None:
        return frozenset(str(value).strip().lower() for value in connector_type_ids)
    return frozenset({str(connector_type_id).strip().lower()}) if connector_type_id is not None else frozenset()


def resolve_configured_slot_binding(
    conformance_connectors: tuple[dict[str, Any], ...],
    *,
    connector_type_id: str | None = None,
    connector_type_ids: tuple[str, ...] | list[str] | None = None,
    build_adapter: Callable[[str, Mapping[str, Any]], Any | None],
) -> Any | None:
    """Resolve one tracker/source-host adapter from an active graph-bound connector surface.

    A connector surface is the frozen graph's connector-binding instance loaded
    from the organisation's configured connector rows. Only connector types
    with a named binding are eligible; the first eligible active surface whose
    builder returns an adapter wins. No surface (or only a missing/disabled/
    non-matching connector) yields ``None`` so the mint records the honest
    unbound slot state instead of claiming reference capabilities. The concrete
    adapter builder is supplied by the caller (the run-creation DB seam) so the
    snapshot package itself stays adapter-free.
    """
    allowed_types = _configured_connector_type_ids(connector_type_id, connector_type_ids)
    for surface in conformance_connectors:
        if not isinstance(surface, Mapping):
            continue
        if surface.get("present") is not True:
            continue
        if str(surface.get("status", "active") or "active").strip().lower() != "active":
            continue
        raw_type = surface.get("connector_type_id")
        if not isinstance(raw_type, str) or raw_type.strip().lower() not in allowed_types:
            continue
        adapter = build_adapter(raw_type, surface)
        if adapter is not None:
            return adapter
    return None


ConnectorBindingResolver = Callable[[tuple[dict[str, Any], ...]], tuple[Any | None, Any | None]]


def _attach_run_snapshot(
    snapshots: tuple[SlotBindingSnapshot, ...],
    *,
    conformance_connectors: tuple[dict[str, Any], ...],
    context: Mapping[str, Any],
) -> tuple[SlotBindingSnapshot, ...]:
    from dataclasses import replace as _replace

    from farna.binding_snapshot.onboarding_snapshot import ONBOARDING_RUN_SNAPSHOT_KEY, build_onboarding_run_snapshot
    from farna.port_contracts import Port as _Port

    by_slot = {snapshot.slot: snapshot for snapshot in snapshots}
    execution_slot = by_slot[_Port.EXECUTION_ENVIRONMENT.value]
    model_slot = by_slot[_Port.MODEL_ENDPOINT.value]
    run_snapshot = build_onboarding_run_snapshot(
        execution_snapshot=execution_slot.to_record(),
        model_snapshot=model_slot.to_record(),
        frozen_profile_config=execution_slot.binding_config.get("environment_profile"),
        conformance_connectors=conformance_connectors,
        context=context,
    )
    updated = _replace(
        execution_slot,
        binding_config={**execution_slot.binding_config, ONBOARDING_RUN_SNAPSHOT_KEY: run_snapshot},
    )
    return tuple(updated if snapshot.slot == execution_slot.slot else snapshot for snapshot in snapshots)


def _resolve_run_snapshot_reference(*, snapshot_id: Any, snapshot_version: int | None) -> tuple[str | None, int | None]:
    """Resolve the workflow snapshot id/version for the run contract snapshot.

    A missing reference stays ``(None, None)`` so the snapshot records it as
    unresolved instead of inventing a version.
    """
    if isinstance(snapshot_id, uuid.UUID):
        resolved_id: str | None = str(snapshot_id)
    elif isinstance(snapshot_id, str) and snapshot_id.strip():
        resolved_id = snapshot_id
    else:
        resolved_id = None
    resolved_version = snapshot_version if isinstance(snapshot_version, int) else None
    return resolved_id, resolved_version


def _resolve_configured_connector_bindings(
    conformance_connectors: tuple[dict[str, Any], ...],
) -> tuple[Any | None, Any | None]:
    tracker = resolve_configured_slot_binding(
        conformance_connectors,
        connector_type_ids=TRACKER_BINDING_IDENTIFIERS,
        build_adapter=build_configured_tracker_binding,
    )
    source_host = resolve_configured_slot_binding(
        conformance_connectors,
        connector_type_ids=SOURCE_HOST_BINDING_IDENTIFIERS,
        build_adapter=build_configured_source_host_binding,
    )
    return tracker, source_host


@dataclass(frozen=True)
class MintRunSnapshotInputs:
    """Grouped inputs for minting one run's binding snapshots."""

    graph_json: Any
    model_backend_pins_json: Any
    environment_profile_id: Any
    pipeline_id: Any = None
    variant_config_snapshot: Any = None
    tracker_binding: Any = None
    source_host_binding: Any = None
    connector_binding_resolver: ConnectorBindingResolver | None = None
    snapshot_id: Any = None
    snapshot_version: int | None = None
    onboarding_source: Mapping[str, Any] | None = None


async def mint_run_binding_snapshot_in_session(
    session: AsyncSession,
    *,
    run_id: uuid.UUID,
    org_id: uuid.UUID,
    inputs: MintRunSnapshotInputs,
) -> tuple[SlotBindingSnapshot, ...]:
    """Build and stage every slot snapshot row for one run (mint-time, same transaction)."""
    pipeline_id = inputs.pipeline_id
    graph_json = inputs.graph_json
    model_backend_pins_json = inputs.model_backend_pins_json
    environment_profile_id = inputs.environment_profile_id
    variant_config_snapshot = inputs.variant_config_snapshot
    tracker_binding = inputs.tracker_binding
    source_host_binding = inputs.source_host_binding
    connector_binding_resolver = inputs.connector_binding_resolver
    snapshot_id = inputs.snapshot_id
    snapshot_version = inputs.snapshot_version
    onboarding_source = inputs.onboarding_source
    profile = await _load_environment_profile(session, org_id=org_id, environment_profile_id=environment_profile_id)
    if isinstance(environment_profile_id, uuid.UUID) and profile is None:
        raise BindingSnapshotMintRefusedError(f"Binding snapshot mint refused: bound environment profile {environment_profile_id} was not found.")
    extra_backend_ids = tuple(
        sorted(
            {
                *_variant_model_backend_ids(variant_config_snapshot),
                *await _load_check_model_backend_ids(session, org_id=org_id, pipeline_id=pipeline_id),
            }
        )
    )
    lookup = await _load_model_backend_lookup(
        session,
        org_id=org_id,
        graph_json=graph_json,
        model_backend_pins_json=model_backend_pins_json,
        extra_model_backend_ids=extra_backend_ids,
    )
    conformance_agents = await _load_conformance_agent_surfaces(
        session,
        org_id=org_id,
        graph_json=graph_json,
    )
    conformance_connectors = await _load_conformance_connector_surfaces(
        session,
        org_id=org_id,
        graph_json=graph_json,
    )
    runner_binding_backends = await _load_runner_binding_backend_surfaces(
        session,
        org_id=org_id,
        conformance_agents=conformance_agents,
    )
    workspace_rules = await load_workspace_rules(session, organisation_id=org_id)
    compiled_rules_digest = getattr(workspace_rules, "compiled_artefact_digest", None)
    agent_versions = await load_agent_versions(session, org_id, pinned_agent_version_ids(graph_json))
    resolved_tracker_binding = tracker_binding
    resolved_source_host_binding = source_host_binding
    if resolved_tracker_binding is None or resolved_source_host_binding is None:
        resolver = connector_binding_resolver or _resolve_configured_connector_bindings
        resolved_tracker, resolved_source_host = resolver(conformance_connectors)
        if resolved_tracker_binding is None:
            resolved_tracker_binding = resolved_tracker
        if resolved_source_host_binding is None:
            resolved_source_host_binding = resolved_source_host
    resolved_snapshot_id, resolved_snapshot_version = _resolve_run_snapshot_reference(
        snapshot_id=snapshot_id,
        snapshot_version=snapshot_version,
    )
    snapshots = build_slot_snapshots(
        graph_json=graph_json,
        model_backend_pins_json=model_backend_pins_json,
        environment_profile=profile,
        model_backend_lookup=lookup,
        extra_model_backend_ids=extra_backend_ids,
        conformance_agents=conformance_agents,
        conformance_connectors=conformance_connectors,
        runner_binding_backends=runner_binding_backends,
        tracker_binding=resolved_tracker_binding,
        source_host_binding=resolved_source_host_binding,
        compiled_rules_digest=compiled_rules_digest if isinstance(compiled_rules_digest, str) else None,
        agent_versions=agent_versions,
    )
    snapshots = _attach_run_snapshot(
        snapshots,
        conformance_connectors=conformance_connectors,
        context={
            "pipeline_id": str(pipeline_id) if pipeline_id is not None else None,
            "snapshot_id": resolved_snapshot_id,
            "snapshot_version": resolved_snapshot_version,
            "source": dict(onboarding_source) if isinstance(onboarding_source, Mapping) else None,
        },
    )
    validate_complete_slot_set(snapshots)
    slot_capabilities = tuple(
        SlotCapabilityFacts(
            slot=slot_snapshot.slot,
            adapter_identifier=slot_snapshot.adapter_identifier,
            resolved_capabilities=slot_snapshot.resolved_capabilities,
        )
        for slot_snapshot in snapshots
    )
    validate_catalogue_bundle_requirements(slot_capabilities, conformance_agents)
    for slot_snapshot in snapshots:
        session.add(RunBindingSnapshot(run_id=run_id, **slot_snapshot.to_record()))
    await session.flush()
    return snapshots


def _rows_to_slots(rows: list[RunBindingSnapshot]) -> tuple[SlotBindingSnapshot, ...]:
    slots = tuple(SlotBindingSnapshot.from_record(row) for row in rows)
    validate_complete_slot_set(slots)
    return slots


async def ensure_run_binding_snapshot_in_session(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    run_id: uuid.UUID,
) -> tuple[SlotBindingSnapshot, ...] | None:
    """Return a run's immutable binding snapshot, minting once only when absent."""
    rows = await _select_run_slot_rows(session, org_id=org_id, run_id=run_id)
    if rows is None:
        return None
    if rows:
        return _rows_to_slots(rows)
    run_result = await session.execute(select(Run).where(Run.id == run_id, Run.organisation_id == org_id))
    run = run_result.scalar_one_or_none()
    if run is None:
        raise BindingSnapshotMintRefusedError(f"Binding snapshot mint refused: run {run_id} was not found.")
    snapshot_result = await session.execute(select(PipelineSnapshot).where(PipelineSnapshot.id == run.snapshot_id))
    snapshot = snapshot_result.scalar_one_or_none()
    if snapshot is None:
        raise BindingSnapshotMintRefusedError(f"Binding snapshot mint refused: run snapshot {run.snapshot_id} was not found.")
    try:
        async with session.begin_nested():
            return await mint_run_binding_snapshot_in_session(
                session,
                run_id=run_id,
                org_id=org_id,
                inputs=MintRunSnapshotInputs(
                    pipeline_id=getattr(run, "pipeline_id", None),
                    graph_json=getattr(snapshot, "graph_json", None),
                    model_backend_pins_json=getattr(snapshot, "model_backend_pins_json", None),
                    environment_profile_id=getattr(snapshot, "environment_profile_id", None),
                    variant_config_snapshot=getattr(run, "variant_config_snapshot", None),
                    snapshot_id=getattr(run, "snapshot_id", None),
                    snapshot_version=getattr(snapshot, "snapshot_version", None),
                ),
            )
    except IntegrityError:
        rows_after = await _select_run_slot_rows(session, org_id=org_id, run_id=run_id)
        if not rows_after:
            raise
        return _rows_to_slots(rows_after)


async def ensure_run_binding_snapshot(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    org_id: uuid.UUID,
    run_id: uuid.UUID,
) -> tuple[SlotBindingSnapshot, ...] | None:
    """Load or mint a run's immutable binding snapshot in a background transaction."""
    async with background_session(org_id, session_factory=session_factory) as session:
        return await ensure_run_binding_snapshot_in_session(session, org_id=org_id, run_id=run_id)


__all__ = [
    "ConnectorBindingResolver",
    "MintRunSnapshotInputs",
    "ensure_run_binding_snapshot",
    "ensure_run_binding_snapshot_in_session",
    "mint_run_binding_snapshot_in_session",
    "resolve_configured_slot_binding",
]
