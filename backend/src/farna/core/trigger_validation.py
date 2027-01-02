"""Shared ``ongoing`` trigger configuration validation (FAR-158).

The ``ongoing`` trigger type keeps a pipeline topped up to a target number of
in-flight (active or queued) runs. Its configuration is validated IDENTICALLY
at every write surface:

* REST ``POST /pipelines/{id}/triggers`` + ``PUT /triggers/{id}``
  (``farna.api.routes.triggers``)
* MCP ``create_trigger`` / ``update_trigger`` (``farna.api.mcp_server``)
* ``PATCH /triggers/{id}/ongoing`` (via the same helper)

Sharing the validator here (rather than importing from ``api.routes.triggers``)
avoids an api -> core import cycle from ``mcp_server``. Non-ongoing trigger
types pass through unvalidated.
"""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from farna.db.models.pipeline_snapshot import PipelineSnapshot

SNAPSHOT_PIN_ERROR = "snapshot_id must refer to a snapshot of this trigger's pipeline"
SNAPSHOT_PIN_TRIGGER_TYPES = ("agent_signal", "cron", "ongoing", "polling")


async def is_valid_snapshot_pin(session: AsyncSession, value: object, *, pipeline_id: uuid.UUID, org_id: uuid.UUID) -> bool:
    if not value:
        return True
    try:
        snapshot_id = uuid.UUID(str(value))
    except ValueError:
        return False
    result = await session.execute(
        select(PipelineSnapshot.id).where(
            PipelineSnapshot.id == snapshot_id,
            PipelineSnapshot.pipeline_id == pipeline_id,
            PipelineSnapshot.organisation_id == org_id,
        )
    )
    return result.scalar_one_or_none() is not None


async def snapshot_exists(session: AsyncSession, snapshot_id: uuid.UUID) -> bool:
    result = await session.execute(select(PipelineSnapshot.id).where(PipelineSnapshot.id == snapshot_id))
    return result.scalar_one_or_none() is not None


async def snapshot_pin_error(session: AsyncSession, value: object, *, trigger_type: str, pipeline_id: uuid.UUID, org_id: uuid.UUID) -> str | None:
    if not value:
        return None
    if trigger_type not in SNAPSHOT_PIN_TRIGGER_TYPES:
        return f"{trigger_type} triggers do not honour a snapshot_id pin (only {', '.join(SNAPSHOT_PIN_TRIGGER_TYPES)} triggers do); omit it, or send snapshot_id: null to remove a stored one"
    if not await is_valid_snapshot_pin(session, value, pipeline_id=pipeline_id, org_id=org_id):
        return SNAPSHOT_PIN_ERROR
    return None


async def require_snapshot_pin(session: AsyncSession, value: object, *, trigger_type: str, pipeline_id: uuid.UUID, org_id: uuid.UUID) -> None:
    error = await snapshot_pin_error(session, value, trigger_type=trigger_type, pipeline_id=pipeline_id, org_id=org_id)
    if error is not None:
        raise HTTPException(status_code=422, detail=error)


def validate_ongoing_config(
    trigger_type: str,
    *,
    max_concurrent_runs: int,
    daily_spend_limit: Decimal | float | None,
    config_json: dict[str, Any] | None,
    pipeline_max_concurrent_runs: int,
) -> None:
    """Validate an ongoing trigger's configuration; raise ``HTTPException(422)`` on failure.

    Rules (FAR-158, DB-enforced by migration 0086):

    * ``daily_spend_limit`` is REQUIRED and must be > 0 — an unbounded daemon
      is a runaway cost hazard.
    * target ``max_concurrent_runs`` must be within 1..20 (the partial CHECK
      ``ck_triggers_ongoing_target_range``).
    * target must NOT exceed the owning pipeline's ``max_concurrent_runs`` —
      the effective pool is ``min(trigger, pipeline)`` at top-up time, so a
      trigger target above the pipeline cap is silently useless (rejected up
      front rather than misconfigured).
    * ``config_json.scan_interval_seconds`` must be >= 60 (the scheduler tick
      is 60s; a lower value would be ignored).

    Any failure — including a non-numeric ``daily_spend_limit`` or
    ``scan_interval_seconds`` (which would otherwise leak a ``TypeError`` /
    ``ValueError`` from the comparison / ``int()`` coercion as an HTTP 500) —
    raises ``HTTPException(422)``. A non-ongoing ``trigger_type`` passes
    through with no checks.
    """
    if trigger_type != "ongoing":
        return

    try:
        spend_limit_ok = daily_spend_limit is not None and daily_spend_limit > 0
    except TypeError:
        spend_limit_ok = False
    if not spend_limit_ok:
        raise HTTPException(
            status_code=422,
            detail="ongoing triggers require daily_spend_limit (must be greater than 0)",
        )
    if not 1 <= max_concurrent_runs <= 20:
        raise HTTPException(
            status_code=422,
            detail="ongoing trigger target max_concurrent_runs must be between 1 and 20",
        )
    if max_concurrent_runs > pipeline_max_concurrent_runs:
        raise HTTPException(
            status_code=422,
            detail=(f"ongoing trigger target max_concurrent_runs cannot exceed the pipeline's max_concurrent_runs ({pipeline_max_concurrent_runs})"),
        )
    try:
        scan_interval = int((config_json or {}).get("scan_interval_seconds") or 60)
    except (TypeError, ValueError):
        raise HTTPException(
            status_code=422,
            detail="ongoing trigger scan_interval_seconds must be an integer (number of seconds)",
        ) from None
    if scan_interval < 60:
        raise HTTPException(
            status_code=422,
            detail="ongoing trigger scan_interval_seconds must be at least 60",
        )


def validate_trigger_config_keys(
    config: dict[str, Any] | None,
    *,
    context: str = "config_json",
) -> None:
    """Reject ``config_json`` keys the trigger engine does not read.

    The ONE write-time gate shared by the REST/MCP trigger routes and the
    library install path (which would otherwise carry a hand-written duplicate).
    A ``None`` or empty config passes through — there are no keys to mis-declare.

    *context* labels the source in the error message (e.g. ``"config_json"`` for
    create, ``"merged config_json"`` for update-after-merge).
    """
    if not config:
        return
    # Lazy: ``trigger_engine`` is a heavy module; importing it at this leaf's
    # module load would drag the engine into every trigger_validation importer.
    from farna.core.trigger_engine import _RECOGNISED_TRIGGER_CONFIG_KEYS

    unrecognised = sorted(set(config) - _RECOGNISED_TRIGGER_CONFIG_KEYS)
    if unrecognised:
        raise HTTPException(
            status_code=400,
            detail=(
                f"{context} contains key(s) the trigger engine does not read: "
                f"{unrecognised}. "
                f"Recognised keys: {sorted(_RECOGNISED_TRIGGER_CONFIG_KEYS)}. "
                "If you intended to filter events, use 'accepted_events' "
                "(event-type gate), 'event_filters' (value gate) or "
                "'event_exclude_filters' (exclusion gate). "
                "To remove a stale key, send it as null "
                '(e.g. {"events": null}).'
            ),
        )
    if "ticket_to_pr" in config:
        from farna.core.ticket_to_pr.config import parse_ticket_to_pr_trigger_config
        from farna.core.ticket_to_pr.service import TicketToPrInputError

        try:
            parse_ticket_to_pr_trigger_config(config["ticket_to_pr"])
        except TicketToPrInputError as exc:
            raise HTTPException(
                status_code=400,
                detail=f"{context} ticket_to_pr block is invalid: {exc}",
            ) from exc
