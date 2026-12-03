"""Report generators and scheduler.

Registers built-in report generators on import. The scheduler module
is loaded by the SAQ worker via ``include`` (Celery removed in PR C).
"""

from farna.core.reports import activity_report, cost_report, quality_report, weekly_digest  # noqa: F401
from farna.core.reports.scheduler import register_report_type


def _register_quality_report() -> None:
    from farna.core.reports.quality_report import (
        deliver_quality_report,
        format_slack_message,
        generate_quality_report,
    )

    register_report_type(
        report_type="quality",
        generator=generate_quality_report,
        formatter=format_slack_message,
        deliverer=deliver_quality_report,
    )


def _register_cost_report() -> None:
    from farna.core.reports.cost_report import (
        deliver_cost_report,
        format_cost_report,
        generate_cost_report,
    )

    register_report_type(
        report_type="cost",
        generator=generate_cost_report,
        formatter=format_cost_report,
        deliverer=deliver_cost_report,
    )


def _register_activity_report() -> None:
    from farna.core.reports.activity_report import (
        deliver_activity_report,
        format_activity_report,
        generate_activity_report,
    )

    register_report_type(
        report_type="activity",
        generator=generate_activity_report,
        formatter=format_activity_report,
        deliverer=deliver_activity_report,
    )


def _register_weekly_digest() -> None:
    from farna.core.reports.weekly_digest import (
        deliver_weekly_digest,
        format_weekly_digest,
        generate_weekly_digest,
    )

    register_report_type(
        report_type="weekly_digest",
        generator=generate_weekly_digest,
        formatter=format_weekly_digest,
        deliverer=deliver_weekly_digest,
    )


_register_quality_report()
_register_cost_report()
_register_activity_report()
_register_weekly_digest()
