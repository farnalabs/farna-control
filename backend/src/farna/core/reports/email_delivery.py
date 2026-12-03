"""Shared email delivery for the scheduled-report generators.

The activity and cost reports format their payloads differently but deliver them
identically: validate the recipient config, send through the shared email
service, and report one delivered-email result. That delivery rule lives here
exactly once so its validation and error messages cannot drift between the two
report types.
"""

from __future__ import annotations

import asyncio
from typing import Any

from farna.core.email_service import EmailSendingError, send_email
from farna.settings import get_settings


async def deliver_email_report(
    payload: dict[str, str],
    recipient_config: dict[str, Any],
    *,
    report_kind: str,
) -> list[dict[str, Any]]:
    """Email a formatted report to its configured recipients.

    ``report_kind`` ("activity", "cost") only names the report in the existing
    per-report error messages; the delivery behaviour itself is identical.
    """
    if recipient_config.get("type") != "email":
        raise ValueError(f"Scheduled {report_kind} reports require an email recipient configuration")
    raw_emails = recipient_config.get("emails")
    if not isinstance(raw_emails, list):
        raise ValueError(f"Scheduled {report_kind} report recipients must be a list")
    emails = [email for email in raw_emails if isinstance(email, str) and email]
    if len(emails) != len(raw_emails) or not emails:
        raise ValueError(f"Scheduled {report_kind} report recipients must be non-empty email strings")

    delivered = await asyncio.to_thread(
        send_email,
        get_settings(),
        emails,
        payload["subject"],
        payload["body_html"],
        payload["body_text"],
    )
    if not delivered:
        raise EmailSendingError(f"SMTP is not configured for scheduled {report_kind} reports")
    return [{"type": "email", "status": "delivered", "recipient_count": len(emails)}]
