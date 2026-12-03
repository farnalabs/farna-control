"""Shared email delivery for scheduled report types.

Each report module keeps its own ``send_email`` / ``get_settings`` names so its
tests can monkeypatch them; the ``deliver_*_report`` functions pass those
callables here. The recipient contract is therefore written once, so a change to
it cannot drift between report types.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

from farna.core.email_service import EmailSendingError
from farna.settings import Settings


async def deliver_email_report(
    report_label: str,
    payload: dict[str, str],
    recipient_config: dict[str, Any],
    *,
    send_email: Callable[..., bool],
    get_settings: Callable[[], Settings],
) -> list[dict[str, Any]]:
    """Deliver a formatted report to its configured email recipients.

    ``report_label`` names the report type in the validation and SMTP-config
    error messages (for example ``"activity"`` or ``"cost"``).
    """
    if recipient_config.get("type") != "email":
        raise ValueError(f"Scheduled {report_label} reports require an email recipient configuration")
    raw_emails = recipient_config.get("emails")
    if not isinstance(raw_emails, list):
        raise ValueError(f"Scheduled {report_label} report recipients must be a list")
    emails = [email for email in raw_emails if isinstance(email, str) and email]
    if len(emails) != len(raw_emails) or not emails:
        raise ValueError(f"Scheduled {report_label} report recipients must be non-empty email strings")

    delivered = await asyncio.to_thread(
        send_email,
        get_settings(),
        emails,
        payload["subject"],
        payload["body_html"],
        payload["body_text"],
    )
    if not delivered:
        raise EmailSendingError(f"SMTP is not configured for scheduled {report_label} reports")
    return [{"type": "email", "status": "delivered", "recipient_count": len(emails)}]
