"""CRUD for the weekly repository and governance digest schedule.

The digest is a product scheduled report (not a library primitive): it is a row
in the shared ``scheduled_reports`` table, fired by the same due-scan and SAQ
job as the cost and activity reports. This module owns only row construction so
the API route does not duplicate the model fields.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from farna.db.models.scheduled_report import ScheduledReport

#: Report-type key registered with :func:`farna.core.reports.scheduler.register_report_type`.
#: Defined here (the lower db layer) so the CRUD and the route can name it
#: without importing core.
WEEKLY_DIGEST_REPORT_TYPE = "weekly_digest"


async def create_weekly_digest_scheduled_report(
    session: AsyncSession,
    *,
    organisation_id: uuid.UUID,
    name: str,
    cron_expression: str,
    recipient_config: dict[str, Any],
    account_id: uuid.UUID,
    next_run_at: datetime,
    config: dict[str, Any] | None = None,
) -> ScheduledReport:
    """Persist a weekly digest schedule.

    The caller validates the cron expression and computes ``next_run_at``. A
    recurring digest stores no fixed period: each fire reports the trailing
    window resolved at fire time, so a weekly schedule never re-sends a stale
    week.
    """
    if next_run_at.tzinfo is None:
        raise ValueError("Scheduled weekly digest next_run_at must be timezone-aware")
    report = ScheduledReport(
        organisation_id=organisation_id,
        name=name,
        report_type=WEEKLY_DIGEST_REPORT_TYPE,
        cron_expression=cron_expression,
        config_json=dict(config or {"schedule_type": "recurring"}),
        recipient_config=dict(recipient_config),
        created_by=account_id,
        next_send_at=next_run_at.astimezone(UTC),
        active=True,
    )
    session.add(report)
    await session.flush()
    return report
