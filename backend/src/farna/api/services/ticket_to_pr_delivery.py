"""Production adapter resolution for the governed ticket-to-PR loop.

A tracker intake delivery whose trigger carries ``config_json.ticket_to_pr``
schedules this service after the run is accepted. It resolves the two named
connector instances through the existing ``ConnectorHub`` (credentials decrypted
once for this delivery, then discarded), wraps the real connectors in the
composition-root tracker and source-host adapters, and executes the governed
loop with its own transaction boundaries.
"""

from __future__ import annotations

import uuid
from contextlib import AsyncExitStack
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from farna.composition_root.source_host import build_source_host_adapter
from farna.composition_root.tracker import build_tracker_adapter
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
from farna.settings import get_settings

_EXPECTED_TRACKER_CONNECTOR_TYPE = "linear"
_EXPECTED_SOURCE_HOST_CONNECTOR_TYPE = "github"


class TicketToPrBindingError(RuntimeError):
    """A configured ticket-to-PR connector binding cannot be used."""

    error_code: str = "ticket_to_pr.connector_binding_invalid"

    def __init__(self, message: str) -> None:
        super().__init__(message)


async def _load_connector_rows(
    session_factory: async_sessionmaker[Any],
    *,
    organisation_id: uuid.UUID,
    run_id: uuid.UUID,
    config: TicketToPrTriggerConfig,
) -> list[ConnectorInstance]:
    connector_ids = [
        config.tracker_connector_instance_id,
        config.source_host_connector_instance_id,
    ]
    async with background_session(organisation_id, session_factory=session_factory) as session:
        rows = (
            (
                await session.execute(
                    select(ConnectorInstance).where(
                        ConnectorInstance.organisation_id == organisation_id,
                        ConnectorInstance.id.in_(connector_ids),
                        ConnectorInstance.status == "active",
                    ),
                )
            )
            .scalars()
            .all()
        )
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
    if pipeline_row is None:
        raise TicketToPrInputError(
            f"ticket_to_pr run {run_id} has no resolvable pipeline in organisation {organisation_id}",
            error_code="ticket_to_pr.pipeline_unavailable",
        )
    pipeline_owner_team_id = pipeline_row.owner_team_id
    for row in rows:
        if connector_team_mismatch(row.visibility, row.owner_team_id, pipeline_owner_team_id):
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
    if str(tracker_row.connector_type_id).strip().lower() != _EXPECTED_TRACKER_CONNECTOR_TYPE:
        raise TicketToPrBindingError(
            f"ticket_to_pr tracker connector {tracker_row.id} has type {tracker_row.connector_type_id!r}; expected {_EXPECTED_TRACKER_CONNECTOR_TYPE!r}",
        )
    if str(source_host_row.connector_type_id).strip().lower() != _EXPECTED_SOURCE_HOST_CONNECTOR_TYPE:
        raise TicketToPrBindingError(
            f"ticket_to_pr source-host connector {source_host_row.id} has type {source_host_row.connector_type_id!r}; expected {_EXPECTED_SOURCE_HOST_CONNECTOR_TYPE!r}",
        )
    return [tracker_row, source_host_row]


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
    rows = await _load_connector_rows(
        factory,
        organisation_id=organisation_id,
        run_id=run_id,
        config=config,
    )
    tracker_row, source_host_row = rows
    async with AsyncExitStack() as stack:
        async with background_session(organisation_id, engine=engine) as secret_session:
            secrets_backend = create_secrets_backend(
                fernet_key=get_settings().fernet_key,
                session=secret_session,
            )
            hub = await stack.enter_async_context(ConnectorHub(secrets_backend=secrets_backend, org_id=str(organisation_id)))
            await hub.initialise(rows)
        skipped = dict(getattr(hub, "skipped", {}) or {})
        for row in rows:
            if row.id in skipped:
                raise TicketToPrBindingError(
                    f"ticket_to_pr connector {row.id} could not be initialised ({skipped[row.id]})",
                )
        tracker_adapter = build_tracker_adapter(
            hub.get(tracker_row.id),
            allowed_operations=tracker_row.allowed_operations,
            visibility=tracker_row.visibility,
            connector_type_id=tracker_row.connector_type_id,
        )
        source_host_adapter = build_source_host_adapter(
            hub.get(source_host_row.id),
            allowed_operations=source_host_row.allowed_operations,
            visibility=source_host_row.visibility,
            connector_type_id=source_host_row.connector_type_id,
        )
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
    "execute_ticket_to_pr_trigger_delivery",
]
