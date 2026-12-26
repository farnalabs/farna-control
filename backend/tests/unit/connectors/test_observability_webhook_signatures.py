"""Webhook signature verification on the Sentry and Datadog connectors."""

from __future__ import annotations

import hashlib
import hmac

import pytest

from farna.connectors.datadog import DatadogConnector
from farna.connectors.sentry import SentryConnector

_SECRET = "webhook-secret-value"


def _sentry_sig(body: bytes, secret: str = _SECRET) -> str:
    return hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def _datadog_sig(body: bytes, secret: str = _SECRET) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def _sentry(secret: str | None = _SECRET) -> SentryConnector:
    return SentryConnector(token="sentry-token", organization="acme", webhook_secret=secret)


def _datadog(secret: str | None = _SECRET) -> DatadogConnector:
    return DatadogConnector(api_key="dd-api", app_key="dd-app", site="us", webhook_secret=secret)


class TestSentryWebhookSignature:
    def test_valid_signature_accepted(self) -> None:
        body = b'{"action":"triggered"}'
        headers = {"Sentry-Hook-Signature": _sentry_sig(body)}

        assert _sentry().verify_webhook_signature(body, headers) is True

    def test_header_lookup_is_case_insensitive(self) -> None:
        body = b"payload"
        headers = {"sentry-hook-signature": _sentry_sig(body)}

        assert _sentry().verify_webhook_signature(body, headers) is True

    def test_wrong_secret_rejected(self) -> None:
        body = b"payload"
        headers = {"Sentry-Hook-Signature": _sentry_sig(body, "other-secret")}

        assert _sentry().verify_webhook_signature(body, headers) is False

    def test_tampered_body_rejected(self) -> None:
        signature = _sentry_sig(b"original")

        assert _sentry().verify_webhook_signature(b"tampered", {"Sentry-Hook-Signature": signature}) is False

    def test_missing_header_rejected(self) -> None:
        assert _sentry().verify_webhook_signature(b"payload", {}) is False

    def test_unset_secret_rejected(self) -> None:
        body = b"payload"
        headers = {"Sentry-Hook-Signature": _sentry_sig(body)}

        assert _sentry(secret=None).verify_webhook_signature(body, headers) is False

    def test_non_ascii_signature_header_rejected_without_raising(self) -> None:
        assert _sentry().verify_webhook_signature(b"payload", {"Sentry-Hook-Signature": "sig-\u00e9"}) is False

    def test_webhook_secret_is_redacted(self) -> None:
        connector = _sentry()

        assert _SECRET in connector._credential_values()


class TestDatadogWebhookSignature:
    def test_valid_prefixed_signature_accepted(self) -> None:
        body = b'{"alert_id":"42"}'
        headers = {"X-Datadog-Webhook-Signature": _datadog_sig(body)}

        assert _datadog().verify_webhook_signature(body, headers) is True

    def test_valid_bare_signature_accepted(self) -> None:
        body = b"payload"
        bare = hmac.new(_SECRET.encode(), body, hashlib.sha256).hexdigest()
        headers = {"X-Datadog-Webhook-Signature": bare}

        assert _datadog().verify_webhook_signature(body, headers) is True

    def test_wrong_secret_rejected(self) -> None:
        body = b"payload"
        headers = {"X-Datadog-Webhook-Signature": _datadog_sig(body, "other-secret")}

        assert _datadog().verify_webhook_signature(body, headers) is False

    def test_tampered_body_rejected(self) -> None:
        signature = _datadog_sig(b"original")

        assert _datadog().verify_webhook_signature(b"tampered", {"X-Datadog-Webhook-Signature": signature}) is False

    def test_missing_header_rejected(self) -> None:
        assert _datadog().verify_webhook_signature(b"payload", {}) is False

    def test_unset_secret_rejected(self) -> None:
        body = b"payload"
        headers = {"X-Datadog-Webhook-Signature": _datadog_sig(body)}

        assert _datadog(secret=None).verify_webhook_signature(body, headers) is False

    def test_non_ascii_signature_header_rejected_without_raising(self) -> None:
        assert _datadog().verify_webhook_signature(b"payload", {"X-Datadog-Webhook-Signature": "sig-\u00e9"}) is False

    def test_webhook_secret_is_redacted(self) -> None:
        connector = _datadog()

        assert _SECRET in connector._credential_values()


def test_unknown_datadog_site_still_rejected() -> None:
    with pytest.raises(ValueError, match="Unknown Datadog site"):
        DatadogConnector(api_key="a", app_key="b", site="mars")
