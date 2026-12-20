"""Weekly repository and governance digest (Slack or email).

The digest is the short channel view of the same provenance-graded activity
report that backs the on-demand ``/api/v1/activity-reports`` view and its
scheduled export (FAR-2924). It calls :func:`generate_activity_report` directly
rather than re-deriving run data, so the digest and the full record cannot
drift: every merged change, gate stop and escalation in the digest is the same
graded row the full report carries.

Cost is the one figure the activity report does not carry. It is read from the
same org-level daily ledger the cost report uses (``org_daily_run_counts`` with
``team_id IS NULL``), so team rows are never double-counted.

The module is registered as report type :data:`WEEKLY_DIGEST_REPORT_TYPE` in
:mod:`farna.core.reports.scheduler`, so a cron-triggered fire generates, formats
and delivers it through the same SAQ path as the activity and cost reports.
Delivery is a Slack incoming webhook, email through the shared email service, or
both; the Slack path reuses the scheduler's SSRF-pinned webhook transport (the
same delivery mechanism the notifier uses).

Every figure is a :class:`~farna.core.reports.activity_report.Fact`, so the
message can render the provenance grade beside the value and a self-reported
agent claim (a pull-request URL) can never be presented as an observed fact.
"""

from __future__ import annotations

import html
import uuid
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import quote

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from farna.core.reports.activity_report import (
    PROVENANCE_DERIVED,
    generate_activity_report,
    make_fact,
)
from farna.core.reports.email_delivery import deliver_email_report
from farna.core.reports.scheduler import _deliver_to_urls
from farna.db.crud.daily_run_count import org_level_predicate
from farna.db.crud.digest_report import WEEKLY_DIGEST_REPORT_TYPE
from farna.db.models.daily_run_count import OrgDailyRunCount
from farna.settings import get_settings

#: Slack renders at most 50 blocks per message; cap the per-section row lists so
#: a busy week can never exceed that or the per-section text limit.
_MAX_LIST_ROWS = 10

#: Closing tag for every ``<ul>`` in the HTML body; one constant avoids repeating
#: the literal at each list end.
_HTML_LIST_CLOSE = "</ul>"

_EMAIL_RECIPIENT_CONFIG = "email"
_SLACK_RECIPIENT_CONFIG = "slack_webhook"
_DIGEST_RECIPIENT_CONFIG = "digest"
_WEBHOOK_RECIPIENT_CONFIG = "webhook"


def _app_base_url(config: Mapping[str, Any]) -> str:
    """Resolve the browser/API origin used for the full-record links.

    The digest is generated at fire time, so the deployment's current public
    URL is the right base (an operator-configured ``base_url`` in the report
    config wins, which keeps unit tests independent of ambient settings).
    """
    configured = config.get("base_url")
    if isinstance(configured, str) and configured.strip():
        return configured.strip().rstrip("/")
    settings = get_settings()
    return str(settings.public_url or "").rstrip("/")


def _digest_links(period: Mapping[str, Any], base_url: str) -> dict[str, str]:
    """Links to the full activity record and its CSV export."""
    start = quote(str(period.get("start", "")), safe="")
    end = quote(str(period.get("end", "")), safe="")
    query = f"date_from={start}&date_to={end}"
    return {
        "activity_report": f"{base_url}/api/v1/activity-reports?{query}",
        "activity_report_csv": f"{base_url}/api/v1/activity-reports?{query}&format=csv",
    }


async def _load_cost_fact(
    session: AsyncSession,
    org_id: uuid.UUID,
    period: Mapping[str, Any],
) -> dict[str, Any]:
    """Read the org-level spend for the period's calendar days.

    The ledger is daily, so the period is widened to whole calendar days: the
    first day of ``start`` through the last day touched before the exclusive
    ``end``. That is the finest granularity the ledger offers, and it is stated
    in the fact source so a reader is never misled about precision.
    """
    start = datetime.fromisoformat(str(period["start"]))
    end = datetime.fromisoformat(str(period["end"]))
    first_day = start.date()
    last_day = (end - timedelta(microseconds=1)).date()
    stmt = select(func.coalesce(func.sum(OrgDailyRunCount.total_spend_usd), 0)).where(
        OrgDailyRunCount.organisation_id == org_id,
        OrgDailyRunCount.run_date >= first_day,
        OrgDailyRunCount.run_date <= last_day,
        org_level_predicate(),
    )
    total = (await session.execute(stmt)).scalar_one()
    return make_fact(
        round(float(total or 0), 6),
        PROVENANCE_DERIVED,
        "sum of org_daily_run_counts.total_spend_usd (org-level rows; daily granularity)",
    )


def _decision(row: Mapping[str, Any]) -> Any:
    decision = row.get("decision")
    return decision.get("value") if isinstance(decision, Mapping) else None


def _human_change_rows(approvals: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Human-authored changes: a human supplied the output at a HITL gate."""
    return [row for row in approvals if _decision(row) == "deliver_manual"]


async def generate_weekly_digest(
    session: AsyncSession,
    org_id: uuid.UUID,
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Generate the weekly digest from the canonical activity report.

    The digest deliberately does not query runs/approvals/audit events itself:
    it delegates to :func:`generate_activity_report` and only restates that
    report's graded rows under channel-friendly headings. ``merged`` is the
    activity report's ``changes``; ``agent_changes`` is that same set minus runs
    whose output a human supplied at a ``deliver_manual`` gate (those appear in
    ``human_changes``); ``human_decisions`` is its ``approvals``;
    ``gates_blocked`` is its ``policy_stops`` plus ``refusals``;
    ``escalations`` is its ``escalations``.
    """
    resolved = config or {}
    report_config: dict[str, Any] = {}
    for key in ("start", "date_from", "end", "date_to"):
        value = resolved.get(key)
        if value is not None:
            report_config[key] = value

    activity = await generate_activity_report(session, org_id, report_config)
    period = activity["period"]
    cost_fact = await _load_cost_fact(session, org_id, period)

    changes: list[dict[str, Any]] = activity["changes"]
    approvals: list[dict[str, Any]] = activity["approvals"]
    policy_stops: list[dict[str, Any]] = activity["policy_stops"]
    refusals: list[dict[str, Any]] = activity["refusals"]
    escalations: list[dict[str, Any]] = activity["escalations"]

    approved = sum(1 for row in approvals if _decision(row) == "approved")
    rejected = sum(1 for row in approvals if _decision(row) == "rejected")
    human_changes = _human_change_rows(approvals)
    # A run whose output a human supplied at a deliver_manual gate is a human
    # change, not an agent change. Split the activity report's delivered rows on
    # the report's own decision rows rather than re-querying anything.
    human_run_ids = {row["run_id"]["value"] for row in human_changes}
    agent_changes = [row for row in changes if row["run_id"]["value"] not in human_run_ids]

    summary = {
        "runs_total": activity["summary"]["total_runs"],
        "agent_changes": make_fact(
            len(agent_changes),
            PROVENANCE_DERIVED,
            "activity report: delivered runs without a human deliver_manual decision",
        ),
        "human_changes": make_fact(
            len(human_changes),
            PROVENANCE_DERIVED,
            "activity report: HITL deliver_manual decisions (human-supplied output)",
        ),
        "human_approvals": make_fact(
            approved,
            PROVENANCE_DERIVED,
            "activity report: HITL approved decisions",
        ),
        "human_rejections": make_fact(
            rejected,
            PROVENANCE_DERIVED,
            "activity report: HITL rejected decisions",
        ),
        "gates_blocked": make_fact(
            len(policy_stops) + len(refusals),
            PROVENANCE_DERIVED,
            "activity report: policy stops plus refused runs",
        ),
        "policy_stops": make_fact(
            len(policy_stops),
            PROVENANCE_DERIVED,
            "activity report: runs stopped by a guardrail/check gate",
        ),
        "refusals": make_fact(
            len(refusals),
            PROVENANCE_DERIVED,
            "activity report: runs whose classification verdict is excluded",
        ),
        "escalations": make_fact(
            len(escalations),
            PROVENANCE_DERIVED,
            "activity report: autonomy gate fired to a human",
        ),
        "cost_usd": cost_fact,
    }

    return {
        "report": WEEKLY_DIGEST_REPORT_TYPE,
        "organisation_id": str(org_id),
        # Reuse the activity report's generation timestamp so the digest and the
        # full record of the same period share one moment of generation.
        "generated_at": activity["generated_at"],
        "period": period,
        "summary": summary,
        "merged": changes,
        "agent_changes": agent_changes,
        "human_changes": human_changes,
        "human_decisions": approvals,
        "gates_blocked": {
            "policy_stops": policy_stops,
            "refusals": refusals,
        },
        "escalations": escalations,
        "cost": {"total_usd": cost_fact},
        "links": _digest_links(period, _app_base_url(resolved)),
        "gaps": activity["gaps"],
    }


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def _format_usd(value: Any) -> str:
    try:
        return f"${float(value):.2f}"
    except (TypeError, ValueError):
        return "$0.00"


def _fact_text(fact: Mapping[str, Any], *, money: bool = False) -> str:
    value = fact.get("value")
    rendered = _format_usd(value) if money else str(value)
    return f"{rendered} ({fact.get('provenance')})"


def _run_path(row: Mapping[str, Any]) -> str:
    links = row.get("links")
    if not isinstance(links, Mapping):
        return ""
    value = links.get("value")
    if not isinstance(value, Mapping):
        return ""
    run = value.get("run")
    return run if isinstance(run, str) else ""


def _absolute_run_url(row: Mapping[str, Any], base_url: str) -> str:
    path = _run_path(row)
    if path.startswith("/") and base_url:
        return f"{base_url}{path}"
    return path


def _run_text(row: Mapping[str, Any]) -> str:
    run_number = (row.get("run_number") or {}).get("value", "?")
    status = (row.get("status") or {}).get("value", "?")
    return f"run #{run_number} — {status}"


def _merged_lines(digest: Mapping[str, Any], base_url: str) -> list[str]:
    rows = digest.get("merged") or []
    lines: list[str] = []
    for row in rows[:_MAX_LIST_ROWS]:
        delivery = (row.get("delivery") or {}).get("value") or {}
        urls = delivery.get("pr_urls") if isinstance(delivery, Mapping) else None
        pr_text = ", ".join(str(url) for url in urls) if isinstance(urls, list) and urls else "no PR link reported"
        url = _absolute_run_url(row, base_url)
        link = f"<{url}|{_run_text(row)}>" if url else _run_text(row)
        lines.append(f"• {link} — {pr_text} (self-reported)")
    if len(rows) > _MAX_LIST_ROWS:
        lines.append(f"… and {len(rows) - _MAX_LIST_ROWS} more (see the full record)")
    return lines


def _blocked_lines(digest: Mapping[str, Any], base_url: str) -> list[str]:
    blocked = digest.get("gates_blocked") or {}
    rows = list(blocked.get("policy_stops") or []) + list(blocked.get("refusals") or [])
    lines: list[str] = []
    for row in rows[:_MAX_LIST_ROWS]:
        error_code = (row.get("error_code") or {}).get("value") or "no error code"
        category = (row.get("category") or {}).get("value", "blocked")
        url = _absolute_run_url(row, base_url)
        link = f"<{url}|{_run_text(row)}>" if url else _run_text(row)
        lines.append(f"• {link} — {category} — {error_code}")
    if len(rows) > _MAX_LIST_ROWS:
        lines.append(f"… and {len(rows) - _MAX_LIST_ROWS} more (see the full record)")
    return lines


def _escalation_lines(digest: Mapping[str, Any], base_url: str) -> list[str]:
    rows = digest.get("escalations") or []
    lines: list[str] = []
    for row in rows[:_MAX_LIST_ROWS]:
        url = _absolute_run_url(row, base_url)
        link = f"<{url}|{_run_text(row)}>" if url else _run_text(row)
        lines.append(f"• {link} — escalated to a human")
    if len(rows) > _MAX_LIST_ROWS:
        lines.append(f"… and {len(rows) - _MAX_LIST_ROWS} more (see the full record)")
    return lines


def _human_change_lines(digest: Mapping[str, Any], base_url: str) -> list[str]:
    rows = digest.get("human_changes") or []
    lines: list[str] = []
    for row in rows[:_MAX_LIST_ROWS]:
        approver = (row.get("approver") or {}).get("value") or {}
        who = approver.get("display_name") or approver.get("email") or "an unknown account"
        review = (row.get("review_id") or {}).get("value", "a review")
        url = _absolute_run_url(row, base_url)
        run = (row.get("run_id") or {}).get("value", "?")
        link = f"<{url}|run {run}>" if url else f"run {run}"
        lines.append(f"• {link} — {review} — {who} supplied the output (deliver_manual)")
    if len(rows) > _MAX_LIST_ROWS:
        lines.append(f"… and {len(rows) - _MAX_LIST_ROWS} more (see the full record)")
    return lines


def _base_url_from_report_url(report_url: Any) -> str:
    """Derive the origin used for absolute run links from the full-report URL."""
    if isinstance(report_url, str) and "://" in report_url:
        return report_url.split("/api/v1/", 1)[0]
    return ""


def _summary_fields(summary: Mapping[str, Any]) -> list[dict[str, str]]:
    return [
        {"type": "mrkdwn", "text": f"*Agent changes*\n{_fact_text(summary['agent_changes'])}"},
        {
            "type": "mrkdwn",
            "text": f"*Human changes (deliver_manual)*\n{_fact_text(summary['human_changes'])}",
        },
        {
            "type": "mrkdwn",
            "text": (f"*Human approvals / rejections*\n{_fact_text(summary['human_approvals'])} / {_fact_text(summary['human_rejections'])}"),
        },
        {"type": "mrkdwn", "text": f"*Gates that blocked*\n{_fact_text(summary['gates_blocked'])}"},
        {"type": "mrkdwn", "text": f"*Escalations*\n{_fact_text(summary['escalations'])}"},
        {"type": "mrkdwn", "text": f"*Cost*\n{_fact_text(summary['cost_usd'], money=True)}"},
    ]


def _slack_blocks(digest: Mapping[str, Any], subject: str) -> list[dict[str, Any]]:
    period = digest.get("period") or {}
    links = digest.get("links") or {}
    report_url = links.get("activity_report")
    base_url = _base_url_from_report_url(report_url)

    blocks: list[dict[str, Any]] = [
        {"type": "header", "text": {"type": "plain_text", "text": subject}},
        {
            "type": "context",
            "elements": [
                {
                    "type": "mrkdwn",
                    "text": f"Period: {period.get('start', '?')} to {period.get('end', '?')}",
                }
            ],
        },
        {"type": "divider"},
        {"type": "section", "fields": _summary_fields(digest["summary"])},
    ]

    merged = _merged_lines(digest, base_url)
    if merged:
        blocks.extend(
            [
                {"type": "divider"},
                {
                    "type": "section",
                    "text": {
                        "type": "mrkdwn",
                        "text": "*Delivered / merged (agent-reported PR links)*\n" + "\n".join(merged),
                    },
                },
            ]
        )

    human = _human_change_lines(digest, base_url)
    if human:
        blocks.extend(
            [
                {"type": "divider"},
                {
                    "type": "section",
                    "text": {"type": "mrkdwn", "text": "*Human changes (deliver_manual)*\n" + "\n".join(human)},
                },
            ]
        )

    blocked = _blocked_lines(digest, base_url)
    if blocked:
        blocks.extend(
            [
                {"type": "divider"},
                {
                    "type": "section",
                    "text": {"type": "mrkdwn", "text": "*Gates that blocked*\n" + "\n".join(blocked)},
                },
            ]
        )

    escalations = _escalation_lines(digest, base_url)
    if escalations:
        blocks.extend(
            [
                {"type": "divider"},
                {
                    "type": "section",
                    "text": {"type": "mrkdwn", "text": "*Escalations*\n" + "\n".join(escalations)},
                },
            ]
        )

    report_link = links.get("activity_report")
    export_link = links.get("activity_report_csv")
    if isinstance(report_link, str) and isinstance(export_link, str):
        blocks.extend(
            [
                {"type": "divider"},
                {
                    "type": "section",
                    "text": {
                        "type": "mrkdwn",
                        "text": (f"*Full record*\n• <{report_link}|Activity report>\n• <{export_link}|CSV export>"),
                    },
                },
            ]
        )

    blocks.append(
        {
            "type": "context",
            "elements": [
                {
                    "type": "mrkdwn",
                    "text": ("Generated by Farna Control. Every figure carries its provenance grade; agent-reported PR links are self-reported and not verified against an SCM."),
                }
            ],
        }
    )
    return blocks


def format_weekly_digest(digest: Mapping[str, Any]) -> dict[str, Any]:
    """Format the digest for email and Slack delivery.

    Returns one payload carrying both shapes so a schedule can deliver to email
    and/or a Slack webhook without a second generator run: ``subject`` /
    ``body_text`` / ``body_html`` for email and ``slack_text`` /
    ``slack_blocks`` for Slack.
    """
    period = digest.get("period") or {}
    links = digest.get("links") or {}
    summary = digest["summary"]
    subject = f"Farna Control weekly digest {period.get('start', '')} to {period.get('end', '')}"

    report_url = links.get("activity_report")
    base_url = _base_url_from_report_url(report_url)

    metric_lines = [
        f"Runs in period: {_fact_text(summary['runs_total'])}",
        f"Agent changes: {_fact_text(summary['agent_changes'])}",
        f"Human changes (deliver_manual): {_fact_text(summary['human_changes'])}",
        f"Human approvals: {_fact_text(summary['human_approvals'])}",
        f"Human rejections: {_fact_text(summary['human_rejections'])}",
        f"Gates that blocked: {_fact_text(summary['gates_blocked'])}",
        f"  policy stops: {_fact_text(summary['policy_stops'])}",
        f"  refusals: {_fact_text(summary['refusals'])}",
        f"Escalations: {_fact_text(summary['escalations'])}",
        f"Cost: {_fact_text(summary['cost_usd'], money=True)}",
    ]

    text_parts: list[str] = [
        subject,
        "",
        "A summary of the provenance-graded activity report. Each figure carries its grade in parentheses.",
        "",
        *metric_lines,
    ]

    merged = _merged_lines(digest, base_url)
    if merged:
        text_parts.extend(["", "Delivered / merged (agent-reported PR links):", *merged])
    human = _human_change_lines(digest, base_url)
    if human:
        text_parts.extend(["", "Human changes (deliver_manual):", *human])
    blocked = _blocked_lines(digest, base_url)
    if blocked:
        text_parts.extend(["", "Gates that blocked:", *blocked])
    escalations = _escalation_lines(digest, base_url)
    if escalations:
        text_parts.extend(["", "Escalations:", *escalations])

    if isinstance(report_url, str):
        text_parts.extend(["", f"Full record: {report_url}"])
    export_url = links.get("activity_report_csv")
    if isinstance(export_url, str):
        text_parts.append(f"CSV export: {export_url}")

    html_parts: list[str] = [
        "<html><body>",
        f"<h2>{html.escape(subject)}</h2>",
        "<p>A summary of the provenance-graded activity report. Each figure carries its grade in parentheses.</p>",
        "<ul>",
    ]
    html_parts.extend(f"<li>{html.escape(line)}</li>" for line in metric_lines)
    html_parts.append(_HTML_LIST_CLOSE)
    if merged:
        html_parts.append("<h3>Delivered / merged (agent-reported PR links)</h3><ul>")
        html_parts.extend(f"<li>{html.escape(line)}</li>" for line in merged)
        html_parts.append(_HTML_LIST_CLOSE)
    if human:
        html_parts.append("<h3>Human changes (deliver_manual)</h3><ul>")
        html_parts.extend(f"<li>{html.escape(line)}</li>" for line in human)
        html_parts.append(_HTML_LIST_CLOSE)
    if blocked:
        html_parts.append("<h3>Gates that blocked</h3><ul>")
        html_parts.extend(f"<li>{html.escape(line)}</li>" for line in blocked)
        html_parts.append(_HTML_LIST_CLOSE)
    if escalations:
        html_parts.append("<h3>Escalations</h3><ul>")
        html_parts.extend(f"<li>{html.escape(line)}</li>" for line in escalations)
        html_parts.append(_HTML_LIST_CLOSE)
    if isinstance(report_url, str):
        html_parts.append(f'<p>Full record: <a href="{html.escape(report_url)}">{html.escape(report_url)}</a></p>')
    if isinstance(export_url, str):
        html_parts.append(f'<p>CSV export: <a href="{html.escape(export_url)}">{html.escape(export_url)}</a></p>')
    html_parts.append("</body></html>")

    return {
        "subject": subject,
        "body_text": "\n".join(text_parts),
        "body_html": "".join(html_parts),
        "slack_text": subject,
        "slack_blocks": _slack_blocks(digest, subject),
    }


# ---------------------------------------------------------------------------
# Delivery
# ---------------------------------------------------------------------------


def _valid_webhook_urls(urls: object) -> bool:
    """True only for a NON-EMPTY list of non-empty URL strings.

    The emptiness check is a separate guard (not folded into ``all()``) because
    ``all()`` over an empty list is True — an empty recipient list must fail
    loudly, not silently deliver nowhere.
    """
    if not isinstance(urls, list):
        return False
    if not urls:
        return False
    return all(isinstance(url, str) and url for url in urls)


async def _deliver_slack(payload: Mapping[str, Any], recipient_config: Mapping[str, Any]) -> list[dict[str, Any]]:
    urls = recipient_config.get("webhook_urls")
    if not isinstance(urls, list) or not _valid_webhook_urls(urls):
        raise ValueError("Scheduled weekly digest Slack recipients must be a list of webhook URLs")
    body = {
        "text": str(payload["slack_text"]),
        "blocks": payload["slack_blocks"],
    }
    return await _deliver_to_urls(
        [str(url) for url in urls],
        body,
        signing_secret=recipient_config.get("signing_secret"),
        request_timeout=recipient_config.get("timeout"),
    )


async def _deliver_email(payload: Mapping[str, Any], emails: list[str]) -> list[dict[str, Any]]:
    email_payload = {
        "subject": str(payload["subject"]),
        "body_text": str(payload["body_text"]),
        "body_html": str(payload["body_html"]),
    }
    return await deliver_email_report(
        email_payload,
        {"type": _EMAIL_RECIPIENT_CONFIG, "emails": emails},
        report_kind="weekly digest",
    )


async def _deliver_generic_webhook(payload: Mapping[str, Any], recipient_config: Mapping[str, Any]) -> list[dict[str, Any]]:
    urls = recipient_config.get("urls")
    if not isinstance(urls, list) or not _valid_webhook_urls(urls):
        raise ValueError("Scheduled weekly digest webhook recipients must be a list of URLs")
    body = {
        "subject": str(payload["subject"]),
        "text": str(payload["body_text"]),
        "format": WEEKLY_DIGEST_REPORT_TYPE,
    }
    return await _deliver_to_urls(
        [str(url) for url in urls],
        body,
        headers=recipient_config.get("headers"),
        signing_secret=recipient_config.get("signing_secret"),
        request_timeout=recipient_config.get("timeout"),
    )


async def deliver_weekly_digest(
    payload: dict[str, Any],
    recipient_config: dict[str, Any],
) -> list[dict[str, Any]]:
    """Deliver a formatted digest to its configured channel(s).

    ``recipient_config["type"]`` selects the channel:

    * ``email`` — ``emails`` list, delivered through the shared email service.
    * ``slack_webhook`` — ``webhook_urls`` list, delivered through the
      SSRF-pinned webhook transport the notifier uses.
    * ``digest`` — both ``emails`` and ``webhook_urls`` in one schedule.
    * ``webhook`` — a generic JSON webhook (``urls``).

    A configuration that names no deliverable recipient raises, so a
    misconfigured schedule fails loudly instead of silently sending nothing.
    """
    config_type = recipient_config.get("type", _EMAIL_RECIPIENT_CONFIG)

    if config_type == _EMAIL_RECIPIENT_CONFIG:
        raw_emails = recipient_config.get("emails")
        if not isinstance(raw_emails, list):
            raise ValueError("Scheduled weekly digest email recipients must be a list")
        return await _deliver_email(payload, [str(email) for email in raw_emails])

    if config_type == _SLACK_RECIPIENT_CONFIG:
        return await _deliver_slack(payload, recipient_config)

    if config_type == _WEBHOOK_RECIPIENT_CONFIG:
        return await _deliver_generic_webhook(payload, recipient_config)

    if config_type == _DIGEST_RECIPIENT_CONFIG:
        results: list[dict[str, Any]] = []
        raw_emails = recipient_config.get("emails")
        if isinstance(raw_emails, list) and raw_emails:
            results.extend(await _deliver_email(payload, [str(email) for email in raw_emails]))
        if recipient_config.get("webhook_urls"):
            results.extend(await _deliver_slack(payload, recipient_config))
        if not results:
            raise ValueError("Scheduled weekly digest requires at least one email recipient or Slack webhook URL")
        return results

    raise ValueError(f"Unsupported weekly digest recipient configuration: {config_type!r}")
