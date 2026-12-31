"""FAR-1177 (ADR 062 S3) autonomy_demoted notifier vocabulary wiring.

Pins the three places that must stay in sync (the notifier constant,
``event_mapper._EVENT_CONFIG`` / templates, and ``AVAILABLE_EVENTS``), the
severity/scope/category, and renders the mapper against the REAL payload the
evaluator's notification builder produces.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

from farna.api.routes.admin_notifications import AVAILABLE_EVENTS
from farna.core import notifier as notifier_module
from farna.core.guardrails.config import AutonomyPolicy, hash_autonomy_policy
from farna.core.notifier.event_mapper import (
    _ACTION_URL_TEMPLATES,
    _BODY_TEMPLATES,
    _EVENT_CONFIG,
    _TITLE_TEMPLATES,
    NotificationEventMapper,
    notification_categories,
)
from farna.core.run_context import autonomy_signals as sig
from farna.db.models.notification import Notification

_EVENT = "autonomy_demoted"
_PIPELINE = uuid.uuid4()


def _report() -> sig.PipelineSignalReport:
    policy = AutonomyPolicy()
    signals, _decision, triggering = sig.evaluate_signal_rules(sig.SignalCounts(bypassed_runs=4, escape_runs=4), policy)
    window_end = datetime(2026, 6, 15, 12, 0, 0, tzinfo=UTC)
    return sig.PipelineSignalReport(
        pipeline_id=_PIPELINE,
        window_start=window_end - timedelta(days=policy.rolling_window_days),
        window_end=window_end,
        policy=policy,
        policy_hash=hash_autonomy_policy(policy),
        signals=signals,
        decision=sig.DECISION_DEMOTION,
        triggering_signals=triggering,
        current_level="fully_autonomous",
        proposed_level="notify_on_complete",
        ceiling="fully_autonomous",
        mode=sig.MODE_ENFORCED,
        demotion_applied=True,
        pipeline_name="Deploy Pipeline",
        owner_team_id=uuid.uuid4(),
        reliability_owner_id=uuid.uuid4(),
    )


def _payload() -> dict[str, object]:
    return sig._demotion_notification_payload(_report())


def test_event_constant_exported() -> None:
    assert "EVENT_AUTONOMY_DEMOTED" in notifier_module.__all__
    assert notifier_module.EVENT_AUTONOMY_DEMOTED == _EVENT


def test_event_has_render_config() -> None:
    assert _EVENT in _EVENT_CONFIG
    config = _EVENT_CONFIG[_EVENT]
    assert config["category"] == "pipeline.autonomy_demoted"
    assert config["level"] == "warning"
    assert config["scope"] == "org"
    assert config["ttl_hours"] > 0


def test_event_has_templates_and_action_url() -> None:
    assert _EVENT in _TITLE_TEMPLATES
    assert _EVENT in _BODY_TEMPLATES
    assert _ACTION_URL_TEMPLATES[_EVENT] == "/pipelines/{pipeline_id}/editor"


def test_event_is_webhook_subscribable() -> None:
    assert _EVENT in AVAILABLE_EVENTS


def test_category_is_user_opt_out_able() -> None:
    assert _EVENT_CONFIG[_EVENT]["category"] in notification_categories()


def test_templates_render_the_real_payload() -> None:
    payload = _payload()
    title = _TITLE_TEMPLATES[_EVENT].format(**payload)
    body = _BODY_TEMPLATES[_EVENT].format(**payload)
    assert "[unknown]" not in title
    assert "[unknown]" not in body
    assert "None" not in title
    assert "None" not in body
    assert payload["pipeline_name"] in title
    assert payload["previous_level"] in body
    assert payload["new_level"] in body


async def test_mapper_creates_notification_without_unknown_placeholder() -> None:
    mapper = NotificationEventMapper()
    session = AsyncMock()
    payload = _payload()
    with patch(
        "farna.core.notifier.event_mapper.create_notification",
        new_callable=AsyncMock,
        return_value=MagicMock(spec=Notification),
    ) as mock_create:
        result = await mapper.create_from_event(
            session,
            org_id=uuid.uuid4(),
            event_type=_EVENT,
            payload=dict(payload),
        )

    assert result is not None
    kwargs = mock_create.call_args.kwargs
    assert "[unknown]" not in kwargs["title"]
    assert "[unknown]" not in kwargs["body"]
    assert kwargs["level"] == "warning"
    assert kwargs["scope"] == "org"
    assert kwargs["dismiss_strategy"] == "org_admin"
    assert kwargs["target_user_id"] is None
    assert kwargs["action_url"] == f"/pipelines/{_PIPELINE}/editor"


async def test_mapper_targets_reliability_owner_when_supplied() -> None:
    mapper = NotificationEventMapper()
    session = AsyncMock()
    report = _report()
    owner_id = report.reliability_owner_id
    assert owner_id is not None
    with patch(
        "farna.core.notifier.event_mapper.create_notification",
        new_callable=AsyncMock,
        return_value=MagicMock(spec=Notification),
    ) as mock_create:
        result = await mapper.create_from_event(
            session,
            org_id=uuid.uuid4(),
            event_type=_EVENT,
            payload=dict(_payload()),
            target_user_id=owner_id,
        )

    assert result is not None
    kwargs = mock_create.call_args.kwargs
    assert kwargs["scope"] == "user"
    assert kwargs["target_user_id"] == owner_id
    assert kwargs["dismiss_strategy"] == "user_only"
    assert kwargs["dismissible_at_scope"] is False
