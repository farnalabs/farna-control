"""Unit tests for the tracker-event intake adapter (FAR-2960).

Covers the three provider field mappings, the provider signature / shared-secret
authentication schemes, the actionable-event gate and the delivery-id dedup key.
Pure functions only — no database, no network.
"""

from __future__ import annotations

import hashlib
import hmac
import time
from typing import Any

import pytest

from farna.core.trigger_engine.tracker_intake import (
    TRACKER_DEDUP_TTL_SECONDS,
    TrackerAuthError,
    TrackerEventNotActionableError,
    TrackerPayloadError,
    authenticate_tracker_delivery,
    map_tracker_event,
)

_SECRET = "provider-secret"


def _sign_prefixed(body: bytes, secret: str = _SECRET) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def _sign_bare(body: bytes, secret: str = _SECRET) -> str:
    return hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def _github_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "action": "opened",
        "issue": {"number": 42, "title": "Ship it", "html_url": "https://github.com/acme/repo/issues/42"},
        "repository": {"full_name": "acme/repo"},
    }
    payload.update(overrides)
    return payload


_GITHUB_BODY = b'{"action":"opened","issue":{"number":42}}'


def _github_headers(**overrides: str) -> dict[str, str]:
    headers = {
        "x-github-event": "issues",
        "x-github-delivery": "delivery-github-1",
        "x-hub-signature-256": _sign_prefixed(_GITHUB_BODY),
    }
    headers.update(overrides)
    return headers


# ---------------------------------------------------------------------------
# Mapping
# ---------------------------------------------------------------------------


def test_github_maps_issue_to_qualified_ref() -> None:
    event = map_tracker_event(
        provider="github",
        config={"tracker_provider": "github"},
        headers=_github_headers(),
        raw_body=_GITHUB_BODY,
        raw_payload=_github_payload(),
    )

    assert event.ticket_id == "acme/repo#42"
    assert event.ref_kind == "github_issue"
    assert event.work_item_ref == "acme/repo#42"
    assert event.provider_event_type == "issues"
    assert event.action == "opened"
    assert event.delivery_id == "delivery-github-1"
    assert event.input_payload["ticket_id"] == "acme/repo#42"
    assert event.input_payload["work_item"] == {"kind": "github_issue", "ref": "acme/repo#42"}
    assert event.input_payload["tracker_event"]["provider"] == "github"


def test_linear_maps_issue_identifier() -> None:
    body = b'{"type":"Issue","action":"update","data":{"identifier":"far 123"}}'
    event = map_tracker_event(
        provider="linear",
        config={"tracker_provider": "linear"},
        headers={"linear-delivery": "delivery-linear-1"},
        raw_body=body,
        raw_payload={
            "type": "Issue",
            "action": "update",
            "data": {"identifier": "far 123", "title": "Do the thing", "state": {"name": "Todo"}},
        },
    )

    assert event.ticket_id == "FAR-123"
    assert event.ref_kind == "linear"
    assert event.work_item_ref == "FAR-123"
    assert event.state == "Todo"
    assert event.delivery_id == "delivery-linear-1"


def test_jira_maps_issue_key() -> None:
    body = b'{"webhookEvent":"jira:issue_created"}'
    event = map_tracker_event(
        provider="jira",
        config={"tracker_provider": "jira"},
        headers={"x-atlassian-webhook-identifier": "delivery-jira-1"},
        raw_body=body,
        raw_payload={
            "webhookEvent": "jira:issue_created",
            "issue": {"key": "proj-9", "fields": {"summary": "An issue", "status": {"name": "To Do"}}},
        },
    )

    assert event.ticket_id == "PROJ-9"
    assert event.ref_kind == "jira"
    assert event.work_item_ref == "PROJ-9"
    assert event.state == "To Do"
    assert event.delivery_id == "delivery-jira-1"


def test_github_title_and_url_are_carried_in_tracker_event() -> None:
    event = map_tracker_event(
        provider="github",
        config={},
        headers=_github_headers(),
        raw_body=_GITHUB_BODY,
        raw_payload=_github_payload(),
    )

    tracker_event = event.input_payload["tracker_event"]
    assert tracker_event["title"] == "Ship it"
    assert tracker_event["url"] == "https://github.com/acme/repo/issues/42"


# ---------------------------------------------------------------------------
# Authentication
# ---------------------------------------------------------------------------


def test_github_signature_is_accepted() -> None:
    result = authenticate_tracker_delivery(
        provider="github",
        secret=_SECRET,
        headers=_github_headers(),
        raw_body=_GITHUB_BODY,
    )

    assert result is None


def test_github_signature_is_rejected_when_wrong() -> None:
    with pytest.raises(TrackerAuthError):
        authenticate_tracker_delivery(
            provider="github",
            secret=_SECRET,
            headers=_github_headers(**{"x-hub-signature-256": "sha256=deadbeef"}),
            raw_body=_GITHUB_BODY,
        )


def test_linear_bare_signature_is_accepted() -> None:
    result = authenticate_tracker_delivery(
        provider="linear",
        secret=_SECRET,
        headers={"linear-signature": _sign_bare(b"linear-body")},
        raw_body=b"linear-body",
    )

    assert result is None


def test_linear_bare_signature_is_rejected_when_wrong() -> None:
    with pytest.raises(TrackerAuthError):
        authenticate_tracker_delivery(
            provider="linear",
            secret=_SECRET,
            headers={"linear-signature": _sign_bare(b"other-body")},
            raw_body=b"linear-body",
        )


def test_jira_prefixed_signature_is_accepted() -> None:
    result = authenticate_tracker_delivery(
        provider="jira",
        secret=_SECRET,
        headers={"x-hub-signature": _sign_prefixed(b"jira-body")},
        raw_body=b"jira-body",
    )

    assert result is None


def test_shared_secret_fallback_is_accepted_when_provider_header_absent() -> None:
    timestamp = int(time.time())
    body = b"github-body"
    signed = f"{timestamp}.".encode() + body
    signature = "sha256=" + hmac.new(_SECRET.encode(), signed, hashlib.sha256).hexdigest()

    result = authenticate_tracker_delivery(
        provider="github",
        secret=_SECRET,
        headers={
            "x-farna-control-timestamp": str(timestamp),
            "x-farna-control-webhook-secret": signature,
        },
        raw_body=body,
    )

    assert result is None


def test_missing_secret_is_refused() -> None:
    with pytest.raises(TrackerAuthError):
        authenticate_tracker_delivery(
            provider="github",
            secret=None,
            headers=_github_headers(),
            raw_body=_GITHUB_BODY,
        )


def test_missing_provider_signature_is_refused_without_shared_secret() -> None:
    with pytest.raises(TrackerAuthError):
        authenticate_tracker_delivery(
            provider="github",
            secret=_SECRET,
            headers={"x-github-event": "issues"},
            raw_body=_GITHUB_BODY,
        )


def test_unsupported_provider_authentication_is_refused() -> None:
    with pytest.raises(TrackerPayloadError):
        authenticate_tracker_delivery(
            provider="asana",
            secret=_SECRET,
            headers={},
            raw_body=b"{}",
        )


# ---------------------------------------------------------------------------
# Actionability
# ---------------------------------------------------------------------------


def test_github_non_issues_event_is_refused() -> None:
    with pytest.raises(TrackerEventNotActionableError):
        map_tracker_event(
            provider="github",
            config={},
            headers=_github_headers(**{"x-github-event": "pull_request"}),
            raw_body=_GITHUB_BODY,
            raw_payload=_github_payload(),
        )


def test_linear_non_issue_event_is_refused() -> None:
    with pytest.raises(TrackerEventNotActionableError):
        map_tracker_event(
            provider="linear",
            config={},
            headers={},
            raw_body=b"{}",
            raw_payload={"type": "Comment", "action": "create", "data": {"identifier": "FAR-1"}},
        )


def test_jira_non_issue_event_is_refused() -> None:
    with pytest.raises(TrackerEventNotActionableError):
        map_tracker_event(
            provider="jira",
            config={},
            headers={},
            raw_body=b"{}",
            raw_payload={"webhookEvent": "comment_created", "issue": {"key": "PROJ-1"}},
        )


def test_non_actionable_action_is_refused() -> None:
    with pytest.raises(TrackerEventNotActionableError):
        map_tracker_event(
            provider="github",
            config={},
            headers=_github_headers(),
            raw_body=_GITHUB_BODY,
            raw_payload=_github_payload(action="closed"),
        )


def test_tracker_actions_override_extends_the_allowlist() -> None:
    event = map_tracker_event(
        provider="github",
        config={"tracker_actions": ["labeled"]},
        headers=_github_headers(),
        raw_body=_GITHUB_BODY,
        raw_payload=_github_payload(action="labeled"),
    )

    assert event.action == "labeled"


def test_state_allowlist_refuses_outside_state() -> None:
    with pytest.raises(TrackerEventNotActionableError):
        map_tracker_event(
            provider="linear",
            config={"tracker_states": ["Ready"]},
            headers={},
            raw_body=b"{}",
            raw_payload={"type": "Issue", "action": "update", "data": {"identifier": "FAR-1", "state": {"name": "Backlog"}}},
        )


def test_state_allowlist_accepts_matching_state() -> None:
    event = map_tracker_event(
        provider="linear",
        config={"tracker_states": ["Ready"]},
        headers={},
        raw_body=b"{}",
        raw_payload={"type": "Issue", "action": "update", "data": {"identifier": "FAR-1", "state": {"name": "Ready"}}},
    )

    assert event.state == "Ready"


# ---------------------------------------------------------------------------
# Payload errors
# ---------------------------------------------------------------------------


def test_missing_ticket_id_is_refused() -> None:
    with pytest.raises(TrackerPayloadError):
        map_tracker_event(
            provider="github",
            config={},
            headers=_github_headers(),
            raw_body=_GITHUB_BODY,
            raw_payload={"action": "opened", "issue": {}, "repository": {"full_name": "acme/repo"}},
        )


def test_unsupported_provider_is_refused() -> None:
    with pytest.raises(TrackerPayloadError):
        map_tracker_event(
            provider="asana",
            config={},
            headers={},
            raw_body=b"{}",
            raw_payload={},
        )


# ---------------------------------------------------------------------------
# Dedup key
# ---------------------------------------------------------------------------


def test_dedup_key_uses_the_provider_delivery_id() -> None:
    first = map_tracker_event(
        provider="github",
        config={},
        headers=_github_headers(**{"x-github-delivery": "delivery-1"}),
        raw_body=_GITHUB_BODY,
        raw_payload=_github_payload(),
    )
    # Same delivery id, DIFFERENT body: the delivery is the same event, so the
    # dedup key must be identical.
    second = map_tracker_event(
        provider="github",
        config={},
        headers=_github_headers(**{"x-github-delivery": "delivery-1"}),
        raw_body=b'{"action":"opened","issue":{"number":42},"volatile":"changed"}',
        raw_payload=_github_payload(),
    )

    assert first.dedup_key == second.dedup_key


def test_dedup_key_differs_between_deliveries() -> None:
    first = map_tracker_event(
        provider="github",
        config={},
        headers=_github_headers(**{"x-github-delivery": "delivery-1"}),
        raw_body=_GITHUB_BODY,
        raw_payload=_github_payload(),
    )
    second = map_tracker_event(
        provider="github",
        config={},
        headers=_github_headers(**{"x-github-delivery": "delivery-2"}),
        raw_body=_GITHUB_BODY,
        raw_payload=_github_payload(),
    )

    assert first.dedup_key != second.dedup_key


def test_dedup_key_falls_back_to_the_body_hash() -> None:
    event = map_tracker_event(
        provider="linear",
        config={},
        headers={},
        raw_body=b"linear-body",
        raw_payload={"type": "Issue", "action": "create", "data": {"identifier": "FAR-1"}},
    )

    assert event.dedup_key == hashlib.sha256(b"linear-body").hexdigest()


def test_tracker_dedup_ttl_is_a_day() -> None:
    assert TRACKER_DEDUP_TTL_SECONDS == 24 * 60 * 60


# ---------------------------------------------------------------------------
# Mapping overrides
# ---------------------------------------------------------------------------


def test_tracker_mapping_override_changes_the_ticket_path() -> None:
    event = map_tracker_event(
        provider="jira",
        config={"tracker_mapping": {"ticket_id": "issue.identifier"}},
        headers={},
        raw_body=b"{}",
        raw_payload={"webhookEvent": "jira:issue_created", "issue": {"identifier": "DEV-7", "key": "PROJ-1"}},
    )

    assert event.ticket_id == "DEV-7"


def test_raw_payload_hash_is_the_sha256_of_the_body() -> None:
    body = b"tracker-body"
    event = map_tracker_event(
        provider="linear",
        config={},
        headers={},
        raw_body=body,
        raw_payload={"type": "Issue", "action": "create", "data": {"identifier": "FAR-1"}},
    )

    assert event.raw_payload_hash == hashlib.sha256(body).hexdigest()


def test_event_carries_a_unique_provider_event_type() -> None:
    # The provider event type is recorded on the run and distinguishes a Linear
    # issue event from, say, a comment event.
    event = map_tracker_event(
        provider="linear",
        config={},
        headers={},
        raw_body=b"{}",
        raw_payload={"type": "Issue", "action": "create", "data": {"identifier": "FAR-1"}},
    )

    assert event.provider_event_type == "Issue"
