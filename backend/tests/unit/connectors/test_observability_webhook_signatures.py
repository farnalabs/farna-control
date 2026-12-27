from __future__ import annotations

import hashlib
import hmac

import pytest

from farna.connectors.datadog import DatadogConnector
from farna.connectors.sentry import SentryConnector

_SECRET = "webhook-secret-value"
_SENTRY_API_TOKEN = "sentry-rest-auth-token"
_DATADOG_API_KEY = "datadog-rest-api-key"
_DATADOG_APP_KEY = "datadog-rest-app-key"


def _sentry_sig(body: bytes, secret: str = _SECRET) -> str:
    return hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def _datadog_sig(body: bytes, secret: str = _SECRET) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def _sentry(*, token: str = _SENTRY_API_TOKEN, webhook_signing_secret: str = _SECRET) -> SentryConnector:
    return SentryConnector(token=token, organization="acme", webhook_signing_secret=webhook_signing_secret)


def _datadog(*, api_key: str = _DATADOG_API_KEY, webhook_signing_secret: str = _SECRET) -> DatadogConnector:
    return DatadogConnector(
        api_key=api_key,
        app_key=_DATADOG_APP_KEY,
        site="us",
        webhook_signing_secret=webhook_signing_secret,
    )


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

    def test_rest_auth_token_is_not_the_signing_key(self) -> None:
        """Real Sentry signs with the integration Client Secret, not the API token."""
        body = b"payload"
        headers = {"Sentry-Hook-Signature": _sentry_sig(body, _SENTRY_API_TOKEN)}

        assert _sentry().verify_webhook_signature(body, headers) is False

    def test_tampered_body_rejected(self) -> None:
        signature = _sentry_sig(b"original")

        assert _sentry().verify_webhook_signature(b"tampered", {"Sentry-Hook-Signature": signature}) is False

    def test_missing_header_rejected(self) -> None:
        assert _sentry().verify_webhook_signature(b"payload", {}) is False

    def test_unset_signing_secret_rejected_without_token_fallback(self) -> None:
        body = b"payload"
        headers = {"Sentry-Hook-Signature": _sentry_sig(body, _SENTRY_API_TOKEN)}

        assert _sentry(webhook_signing_secret="").verify_webhook_signature(body, headers) is False

    def test_non_ascii_signature_header_rejected_without_raising(self) -> None:
        assert _sentry().verify_webhook_signature(b"payload", {"Sentry-Hook-Signature": "sig-\u00e9"}) is False

    def test_api_credential_and_signing_secret_are_redacted(self) -> None:
        connector = _sentry()

        values = connector._credential_values()
        assert _SENTRY_API_TOKEN in values
        assert _SECRET in values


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

    def test_shared_secret_custom_header_accepted(self) -> None:
        body = b"payload"
        headers = {"X-Datadog-Webhook-Signature": _SECRET}

        assert _datadog().verify_webhook_signature(body, headers) is True

    def test_wrong_secret_rejected(self) -> None:
        body = b"payload"
        headers = {"X-Datadog-Webhook-Signature": _datadog_sig(body, "other-secret")}

        assert _datadog().verify_webhook_signature(body, headers) is False

    def test_rest_api_key_is_not_the_signing_key(self) -> None:
        """DD-API-KEY is the REST credential; the HMAC key is the dedicated secret."""
        body = b"payload"
        headers = {"X-Datadog-Webhook-Signature": _datadog_sig(body, _DATADOG_API_KEY)}

        assert _datadog().verify_webhook_signature(body, headers) is False

    def test_rest_api_key_is_rejected_as_shared_secret_header(self) -> None:
        body = b"payload"
        headers = {"X-Datadog-Webhook-Signature": _DATADOG_API_KEY}

        assert _datadog().verify_webhook_signature(body, headers) is False

    def test_tampered_body_rejected(self) -> None:
        signature = _datadog_sig(b"original")

        assert _datadog().verify_webhook_signature(b"tampered", {"X-Datadog-Webhook-Signature": signature}) is False

    def test_missing_header_rejected(self) -> None:
        assert _datadog().verify_webhook_signature(b"payload", {}) is False

    def test_unset_signing_secret_rejected_without_api_key_fallback(self) -> None:
        body = b"payload"
        headers = {"X-Datadog-Webhook-Signature": _datadog_sig(body, _DATADOG_API_KEY)}

        assert _datadog(webhook_signing_secret="").verify_webhook_signature(body, headers) is False

    def test_non_ascii_signature_header_rejected_without_raising(self) -> None:
        assert _datadog().verify_webhook_signature(b"payload", {"X-Datadog-Webhook-Signature": "sig-\u00e9"}) is False

    def test_api_credential_and_signing_secret_are_redacted(self) -> None:
        connector = _datadog()

        values = connector._credential_values()
        assert _DATADOG_API_KEY in values
        assert _DATADOG_APP_KEY in values
        assert _SECRET in values


def test_unknown_datadog_site_still_rejected() -> None:
    with pytest.raises(ValueError, match="Unknown Datadog site"):
        DatadogConnector(api_key="a", app_key="b", site="mars")
