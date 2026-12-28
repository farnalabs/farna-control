from __future__ import annotations

import uuid
from collections.abc import Iterable, Sequence
from contextlib import AsyncExitStack
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from farna.composition_root.source_host import (
    build_gitlab_source_host_adapter,
    build_source_host_adapter,
)
from farna.composition_root.tracker import (
    build_jira_tracker_adapter,
    build_tracker_adapter,
)
from farna.core.connector_hub import ConnectorHub
from farna.core.secrets_backend import create_secrets_backend
from farna.core.team_visibility import connector_team_mismatch
from farna.core.ticket_to_pr.config import TicketToPrTriggerConfig, parse_ticket_to_pr_trigger_config
from farna.core.ticket_to_pr.policy import TicketToPrPolicyGate
from farna.core.ticket_to_pr.service import TicketToPrInputError, TicketToPrOutcome, execute_governed_ticket_to_pr
from farna.db.background import background_session
from farna.db.models.connector_instance import ConnectorInstance
from farna.db.models.pipeline import Pipeline
from farna.db.models.run import Run
from farna.db.models.run_binding_snapshot import RunBindingSnapshot
from farna.reference_bindings import (
    BETA_SOURCE_HOST_BINDING,
    BETA_TRACKER_BINDING,
    GITLAB_SOURCE_HOST_BINDING,
    JIRA_TRACKER_BINDING,
    SOURCE_HOST_BINDING_IDENTIFIERS,
    TRACKER_BINDING_IDENTIFIERS,
)
from farna.settings import get_settings

_TRACKER_SLOT = "tracker"
_SOURCE_HOST_SLOT = "source_host"
_UNBOUND_ADAPTER_PREFIX = "unbound:"


class TicketToPrBindingError(RuntimeError):
    """A configured ticket-to-PR connector binding cannot be used."""

    error_code: str = "ticket_to_pr.connector_binding_invalid"

    def __init__(self, message: str) -> None:
        super().__init__(message)


def _normalized_connector_type(value: object) -> str:
    return value.strip().lower() if isinstance(value, str) else ""


def _snapshot_binding_identifier(
    snapshots_by_slot: dict[str, RunBindingSnapshot],
    *,
    slot: str,
    allowed_identifiers: tuple[str, ...],
) -> str | None:
    snapshot = snapshots_by_slot.get(slot)
    if snapshot is None:
        return None
    identifier = _normalized_connector_type(getattr(snapshot, "adapter_identifier", None))
    if not identifier or identifier.startswith(_UNBOUND_ADAPTER_PREFIX):
        return None
    if identifier not in allowed_identifiers:
        raise TicketToPrBindingError(
            f"ticket_to_pr run binding snapshot for slot {slot!r} selected unsupported binding {snapshot.adapter_identifier!r}",
        )
    return identifier


def connector_team_mismatch_rows(
    rows: Iterable[ConnectorInstance],
    *,
    pipeline_owner_team_id: uuid.UUID | None,
) -> list[ConnectorInstance]:
    """Return the connector rows whose team visibility mismatches the pipeline owner."""
    return [row for row in rows if connector_team_mismatch(row.visibility, row.owner_team_id, pipeline_owner_team_id)]


async def load_active_connector_rows(
    *,
    organisation_id: uuid.UUID,
    connector_ids: Sequence[uuid.UUID],
    engine: AsyncEngine | None = None,
    session_factory: async_sessionmaker[Any] | None = None,
) -> list[ConnectorInstance]:
    """Load the named active connector rows for one organisation."""
    async with background_session(organisation_id, engine=engine, session_factory=session_factory) as session:
        rows = (
            (
                await session.execute(
                    select(ConnectorInstance).where(
                        ConnectorInstance.organisation_id == organisation_id,
                        ConnectorInstance.id.in_(list(connector_ids)),
                        ConnectorInstance.status == "active",
                        ConnectorInstance.deleted_at.is_(None),
                    ),
                )
            )
            .scalars()
            .all()
        )
    return list(rows)


async def initialise_connector_hub(
    stack: AsyncExitStack,
    *,
    organisation_id: uuid.UUID,
    engine: AsyncEngine,
    rows: Sequence[ConnectorInstance],
) -> tuple[ConnectorHub, dict[Any, Any]]:
    """Initialise one connector hub over the named connector rows."""
    async with background_session(organisation_id, engine=engine) as secret_session:
        secrets_backend = create_secrets_backend(
            fernet_key=get_settings().fernet_key,
            session=secret_session,
        )
        hub = await stack.enter_async_context(ConnectorHub(secrets_backend=secrets_backend, org_id=str(organisation_id)))
        await hub.initialise(list(rows))
    return hub, dict(getattr(hub, "skipped", {}) or {})


async def _load_connector_rows(
    session_factory: async_sessionmaker[Any],
    *,
    organisation_id: uuid.UUID,
    run_id: uuid.UUID,
    config: TicketToPrTriggerConfig,
) -> tuple[ConnectorInstance, ConnectorInstance, str, str]:
    connector_ids = [
        config.tracker_connector_instance_id,
        config.source_host_connector_instance_id,
    ]
    rows = await load_active_connector_rows(
        organisation_id=organisation_id,
        connector_ids=connector_ids,
        session_factory=session_factory,
    )
    async with background_session(organisation_id, session_factory=session_factory) as session:
        pipeline_row = (
            await session.execute(
                select(Pipeline.id, Pipeline.owner_team_id)
                .join(Run, Run.pipeline_id == Pipeline.id)
                .where(
                    Run.id == run_id,
                    Run.organisation_id == organisation_id,
                    Pipeline.organisation_id == organisation_id,
                ),
            )
        ).one_or_none()
        snapshot_rows = (
            (
                await session.execute(
                    select(RunBindingSnapshot).where(
                        RunBindingSnapshot.run_id == run_id,
                        RunBindingSnapshot.slot.in_([_TRACKER_SLOT, _SOURCE_HOST_SLOT]),
                    ),
                )
            )
            .scalars()
            .all()
        )
    if pipeline_row is None:
        raise TicketToPrInputError(
            f"ticket_to_pr run {run_id} has no resolvable pipeline in organisation {organisation_id}",
            error_code="ticket_to_pr.pipeline_unavailable",
        )
    pipeline_owner_team_id = pipeline_row.owner_team_id
    mismatched_rows = connector_team_mismatch_rows(rows, pipeline_owner_team_id=pipeline_owner_team_id)
    if mismatched_rows:
        row = mismatched_rows[0]
        raise TicketToPrBindingError(
            f"ticket_to_pr connector {row.id} is team-private (owner team {row.owner_team_id}) and is not usable by pipeline owner team {pipeline_owner_team_id}",
        )
    by_id = {row.id: row for row in rows}
    tracker_row = by_id.get(config.tracker_connector_instance_id)
    source_host_row = by_id.get(config.source_host_connector_instance_id)
    if tracker_row is None:
        raise TicketToPrInputError(
            f"ticket_to_pr tracker connector {config.tracker_connector_instance_id} is not an active connector in this organisation",
            error_code="ticket_to_pr.connector_unavailable",
        )
    if source_host_row is None:
        raise TicketToPrInputError(
            f"ticket_to_pr source-host connector {config.source_host_connector_instance_id} is not an active connector in this organisation",
            error_code="ticket_to_pr.connector_unavailable",
        )
    tracker_type = _normalized_connector_type(tracker_row.connector_type_id)
    if tracker_type not in TRACKER_BINDING_IDENTIFIERS:
        raise TicketToPrBindingError(
            f"ticket_to_pr tracker connector {tracker_row.id} has type {tracker_row.connector_type_id!r}; supported tracker bindings: {', '.join(TRACKER_BINDING_IDENTIFIERS)}",
        )
    source_host_type = _normalized_connector_type(source_host_row.connector_type_id)
    if source_host_type not in SOURCE_HOST_BINDING_IDENTIFIERS:
        raise TicketToPrBindingError(
            f"ticket_to_pr source-host connector {source_host_row.id} has type {source_host_row.connector_type_id!r}; supported source-host bindings: {', '.join(SOURCE_HOST_BINDING_IDENTIFIERS)}",
        )
    snapshots_by_slot = {str(row.slot): row for row in snapshot_rows}
    tracker_snapshot_binding = _snapshot_binding_identifier(
        snapshots_by_slot,
        slot=_TRACKER_SLOT,
        allowed_identifiers=TRACKER_BINDING_IDENTIFIERS,
    )
    if tracker_snapshot_binding is not None and tracker_type != tracker_snapshot_binding:
        raise TicketToPrBindingError(
            f"ticket_to_pr tracker connector {tracker_row.id} has type {tracker_row.connector_type_id!r} but the run mint snapshot bound the tracker slot to {tracker_snapshot_binding!r}",
        )
    source_host_snapshot_binding = _snapshot_binding_identifier(
        snapshots_by_slot,
        slot=_SOURCE_HOST_SLOT,
        allowed_identifiers=SOURCE_HOST_BINDING_IDENTIFIERS,
    )
    if source_host_snapshot_binding is not None and source_host_type != source_host_snapshot_binding:
        raise TicketToPrBindingError(
            f"ticket_to_pr source-host connector {source_host_row.id} has type {source_host_row.connector_type_id!r} but the run mint snapshot bound the source-host slot to {source_host_snapshot_binding!r}",
        )
    return (
        tracker_row,
        source_host_row,
        tracker_snapshot_binding or tracker_type,
        source_host_snapshot_binding or source_host_type,
    )


def assemble_tracker_adapter(binding_identifier: str, connector: Any, row: ConnectorInstance) -> Any:
    builders = {
        BETA_TRACKER_BINDING: build_tracker_adapter,
        JIRA_TRACKER_BINDING: build_jira_tracker_adapter,
    }
    builder = builders[binding_identifier]
    return builder(
        connector,
        allowed_operations=row.allowed_operations,
        visibility=row.visibility,
        connector_type_id=row.connector_type_id,
    )


def assemble_source_host_adapter(binding_identifier: str, connector: Any, row: ConnectorInstance) -> Any:
    builders = {
        BETA_SOURCE_HOST_BINDING: build_source_host_adapter,
        GITLAB_SOURCE_HOST_BINDING: build_gitlab_source_host_adapter,
    }
    builder = builders[binding_identifier]
    return builder(
        connector,
        allowed_operations=row.allowed_operations,
        visibility=row.visibility,
        connector_type_id=row.connector_type_id,
    )


async def execute_ticket_to_pr_trigger_delivery(
    *,
    engine: AsyncEngine,
    organisation_id: uuid.UUID,
    run_id: uuid.UUID,
    raw_config: Any,
) -> TicketToPrOutcome:
    """Run the governed ticket-to-PR loop for a tracker-created run."""
    config = parse_ticket_to_pr_trigger_config(raw_config)
    factory = async_sessionmaker(engine, expire_on_commit=False, autobegin=False)
    tracker_row, source_host_row, tracker_binding, source_host_binding = await _load_connector_rows(
        factory,
        organisation_id=organisation_id,
        run_id=run_id,
        config=config,
    )
    rows = [tracker_row, source_host_row]
    async with AsyncExitStack() as stack:
        hub, skipped = await initialise_connector_hub(
            stack,
            organisation_id=organisation_id,
            engine=engine,
            rows=rows,
        )
        for row in rows:
            if row.id in skipped:
                raise TicketToPrBindingError(
                    f"ticket_to_pr connector {row.id} could not be initialised ({skipped[row.id]})",
                )
        tracker_adapter = assemble_tracker_adapter(tracker_binding, hub.get(tracker_row.id), tracker_row)
        source_host_adapter = assemble_source_host_adapter(source_host_binding, hub.get(source_host_row.id), source_host_row)
        return await execute_governed_ticket_to_pr(
            factory,
            organisation_id=organisation_id,
            run_id=run_id,
            tracker=tracker_adapter,
            source_host=source_host_adapter,
            repository=config.repository,
            base_branch=config.base_branch,
            policy_gate=TicketToPrPolicyGate.default(),
        )


__all__ = [
    "TicketToPrBindingError",
    "assemble_source_host_adapter",
    "assemble_tracker_adapter",
    "connector_team_mismatch_rows",
    "execute_ticket_to_pr_trigger_delivery",
    "initialise_connector_hub",
    "load_active_connector_rows",
]
