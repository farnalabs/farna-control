"""Unit tests for the canonical credential scrubber (OBS-02)."""

from __future__ import annotations

from typing import Any

import pytest

from farna.credential_redaction import (
    REDACTED_VALUE,
    SENSITIVE_VALUE_MASK,
    is_sensitive_field_name,
    is_sensitive_key,
    mask_secret_values_in_text,
    scrub_credentials,
    scrub_text_credentials,
)

_SEEDED_CREDENTIAL = "ghp_" + ("a" * 40)


def test_masks_secret_value_in_string() -> None:
    scrubbed, changed = scrub_credentials(f"token {_SEEDED_CREDENTIAL}")

    assert changed is True
    assert _SEEDED_CREDENTIAL not in scrubbed
    assert SENSITIVE_VALUE_MASK in scrubbed


def test_leaves_plain_string_unchanged() -> None:
    value = "ordinary text"

    scrubbed, changed = scrub_credentials(value)

    assert changed is False
    assert scrubbed is value


def test_scrubs_sensitive_key_at_any_depth() -> None:
    payload: dict[str, Any] = {
        "api_key": "opaque-api-secret",
        "nested": [{"password": "opaque-password"}],
        "safe": "ok",
    }

    scrubbed, changed = scrub_credentials(payload)

    assert changed is True
    assert scrubbed["api_key"] == REDACTED_VALUE
    assert scrubbed["nested"][0]["password"] == REDACTED_VALUE
    assert scrubbed["safe"] == "ok"
    assert payload["api_key"] == "opaque-api-secret"


def test_scrubs_sensitive_key_value_in_list() -> None:
    payload = [{"secret": "opaque"}, "plain"]

    scrubbed, changed = scrub_credentials(payload)

    assert changed is True
    assert scrubbed[0]["secret"] == REDACTED_VALUE
    assert scrubbed[1] == "plain"


def test_credentials_container_preserves_shape_and_scrubs_leaves() -> None:
    payload = {"credentials": {"api_key": "opaque-api-secret", "note": "opaque-note"}}

    scrubbed, changed = scrub_credentials(payload)

    assert changed is True
    assert scrubbed["credentials"]["api_key"] == REDACTED_VALUE
    assert scrubbed["credentials"]["note"] == REDACTED_VALUE


def test_underscore_system_keys_are_preserved() -> None:
    payload = {"_coalesce_key": "github:o/r:pr:1", "_ci_failure_coalesce_key": "github:o/r:pr:1"}

    scrubbed, changed = scrub_credentials(payload)

    assert changed is False
    assert scrubbed is payload


def test_sensitive_list_values_are_scrubbed() -> None:
    payload = {"api_keys": ["opaque-secret", "another-opaque-secret"]}

    scrubbed, changed = scrub_credentials(payload)

    assert changed is True
    assert scrubbed["api_keys"] == [REDACTED_VALUE, REDACTED_VALUE]


def test_credential_named_underscore_key_is_scrubbed() -> None:
    payload = {"_api_key": "opaque-secret"}

    scrubbed, changed = scrub_credentials(payload)

    assert changed is True
    assert scrubbed["_api_key"] == REDACTED_VALUE


def test_credential_metadata_keys_are_not_scrubbed() -> None:
    payload = {
        "credential_class": "browser",
        "key_scope": "org",
        "key_id": "key-1",
        "api_key_id": "key-2",
        "key_name": "primary",
        "private": False,
    }

    scrubbed, changed = scrub_credentials(payload)

    assert changed is False
    assert scrubbed is payload


def test_credential_registry_key_is_scrubbed() -> None:
    payload = {"kubeconfig_data": {"cluster": "opaque"}}

    scrubbed, changed = scrub_credentials(payload)

    assert changed is True
    assert scrubbed["kubeconfig_data"] == {"cluster": REDACTED_VALUE}


def test_non_string_scalar_under_sensitive_key_is_preserved() -> None:
    payload = {"api_key": 12345}

    scrubbed, changed = scrub_credentials(payload)

    assert changed is False
    assert scrubbed is payload


def test_forced_scrub_replaces_top_level_string() -> None:
    scrubbed, changed = scrub_credentials("opaque-secret", force_scrub=True)

    assert changed is True
    assert scrubbed == REDACTED_VALUE


def test_already_masked_bullet_value_is_preserved() -> None:
    payload = {"api_key": SENSITIVE_VALUE_MASK}

    scrubbed, changed = scrub_credentials(payload)

    assert changed is False
    assert scrubbed is payload


def test_preserves_non_credential_metadata_keys() -> None:
    payload: dict[str, Any] = {
        "argument_keys": ["path"],
        "input_tokens": 1,
        "output_tokens": 2,
        "total_tokens": 3,
    }

    scrubbed, changed = scrub_credentials(payload)

    assert changed is False
    assert scrubbed is payload


def test_scrub_keys_false_only_masks_values() -> None:
    payload = {"api_key": "opaque-api-secret"}

    scrubbed, changed = scrub_credentials(payload, scrub_keys=False)

    assert changed is False
    assert scrubbed is payload


def test_sensitive_key_already_sentinel_is_unchanged() -> None:
    payload = {"password": REDACTED_VALUE}

    scrubbed, changed = scrub_credentials(payload)

    assert changed is False
    assert scrubbed is payload


def test_non_string_scalar_is_unchanged() -> None:
    for value in (123, True, None):
        scrubbed, changed = scrub_credentials(value)
        assert changed is False
        assert scrubbed == value


def test_unchanged_mapping_returns_same_object() -> None:
    payload = {"status": "ok", "nested": {"count": 1}}

    scrubbed, changed = scrub_credentials(payload)

    assert changed is False
    assert scrubbed is payload


def test_unchanged_list_returns_same_object() -> None:
    payload = ["plain", {"status": "ok"}]

    scrubbed, changed = scrub_credentials(payload)

    assert changed is False
    assert scrubbed is payload


def test_sensitive_key_classifiers_cover_credential_fields_and_wholesale_names() -> None:
    assert is_sensitive_key("kubeconfig_data") is True
    assert is_sensitive_field_name("oidc_providers") is True
    assert is_sensitive_field_name("status") is False


@pytest.mark.parametrize(
    "secret",
    [
        "sk-proj-" + ("A" * 24),
        "sk-or-v1-" + ("b" * 24),
        "glpat-" + ("c" * 20),
        "lin_api_" + ("d" * 24),
        "npm_" + ("e" * 24),
        "secret_" + ("f" * 20),
        "xapp-" + ("g" * 14),
        "DD-API-KEY: " + ("a1" * 16),
        "n8n_api_key: " + ("H" * 24),
        "u+" + ("1" * 24),
        "sentry_auth_token: " + ("J" * 34),
        "-----BEGIN PRIVATE KEY-----",
    ],
    ids=[
        "sk-proj",
        "sk-or-v1",
        "glpat",
        "lin-api",
        "npm",
        "secret",
        "xapp",
        "datadog",
        "n8n",
        "u-plus",
        "sentry",
        "private-key-header",
    ],
)
def test_masks_extended_secret_value_formats(secret: str) -> None:
    scrubbed, changed = scrub_credentials(f"value {secret} trailing")

    assert changed is True
    assert secret not in scrubbed
    assert SENSITIVE_VALUE_MASK in scrubbed


def test_scrubs_camelcase_and_compound_credential_keys() -> None:
    payload: dict[str, Any] = {
        "accessToken": "opaque-access",
        "clientSecret": "opaque-client",
        "refreshToken": "opaque-refresh",
        "privateKey": "opaque-private",
        "secret_value": "opaque-secret-value",
        "token_value": "opaque-token-value",
    }

    scrubbed, changed = scrub_credentials(payload)

    assert changed is True
    assert scrubbed["accessToken"] == REDACTED_VALUE
    assert scrubbed["clientSecret"] == REDACTED_VALUE
    assert scrubbed["refreshToken"] == REDACTED_VALUE
    assert scrubbed["privateKey"] == REDACTED_VALUE
    assert scrubbed["secret_value"] == REDACTED_VALUE
    assert scrubbed["token_value"] == REDACTED_VALUE


def test_credential_metadata_camelcase_keys_are_not_scrubbed() -> None:
    payload: dict[str, Any] = {
        "accessTokenId": "token-1",
        "tokenCount": 3,
        "credentialClass": "browser",
        "secretName": "primary",
    }

    scrubbed, changed = scrub_credentials(payload)

    assert changed is False
    assert scrubbed is payload


def test_scrub_text_credentials_handles_none_and_non_string() -> None:
    from typing import cast

    assert scrub_text_credentials(None) is None
    assert scrub_text_credentials(cast(Any, 12345)) == "12345"


def test_scrub_text_credentials_masks_secret_values() -> None:
    seeded = "ghp_" + ("a" * 40)
    scrubbed = scrub_text_credentials(f"failed with {seeded}")
    assert scrubbed is not None
    assert seeded not in scrubbed


def test_masks_credentials_embedded_in_mapping_keys() -> None:
    url = f"https://x-access-token:{_SEEDED_CREDENTIAL}@github.com/farnalabs/farna-control/pull/1"
    payload: dict[str, Any] = {url: "declared"}

    scrubbed, changed = scrub_credentials(payload)

    assert changed is True
    assert _SEEDED_CREDENTIAL not in str(scrubbed)
    masked_key = next(iter(scrubbed))
    assert SENSITIVE_VALUE_MASK in masked_key
    assert scrubbed[masked_key] == "declared"


def test_scrubs_tuple_under_sensitive_key_and_nested_tuple() -> None:
    payload: dict[str, Any] = {
        "api_key": ("secret-1", "secret-2"),
        "nested": ("plain", f"use {_SEEDED_CREDENTIAL}"),
    }

    scrubbed, changed = scrub_credentials(payload)

    assert changed is True
    assert scrubbed["api_key"] == (REDACTED_VALUE, REDACTED_VALUE)
    assert scrubbed["nested"][0] == "plain"
    assert scrubbed["nested"][1] != f"use {_SEEDED_CREDENTIAL}"
    assert _SEEDED_CREDENTIAL not in str(scrubbed)


def test_non_string_mapping_key_is_preserved() -> None:
    payload: dict[Any, Any] = {1: "plain", "safe": "ok"}

    scrubbed, changed = scrub_credentials(payload)

    assert changed is False
    assert scrubbed is payload


@pytest.mark.parametrize(
    "text",
    [
        "The task-orchestration-pipeline handles retries.",
        "Run the risk-assessment-and-mitigation plan.",
        "Ask-the-orchestrator-to-continue with the rollout.",
    ],
)
def test_hyphenated_prose_is_not_over_redacted(text: str) -> None:
    scrubbed, changed = scrub_credentials(text)

    assert changed is False
    assert scrubbed == text


@pytest.mark.parametrize(
    "secret",
    [
        "sk-" + ("A" * 24),
        "sk-proj-" + ("A" * 24),
        "sk-or-v1-" + ("b" * 24),
        "sk-ant-" + ("C" * 24),
        "sk_live_" + ("a" * 24),
        "rk_live_" + ("a" * 24),
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0In0.signature",
        "postgres://user:supersecret@localhost/db",
    ],
    ids=[
        "sk-plain",
        "sk-proj",
        "sk-or-v1",
        "sk-ant",
        "sk-live",
        "rk-live",
        "jwt",
        "connection-string",
    ],
)
def test_real_secret_shapes_still_masked_at_token_boundaries(secret: str) -> None:
    scrubbed, changed = scrub_credentials(f"value {secret} trailing")

    assert changed is True
    assert secret not in scrubbed
    assert SENSITIVE_VALUE_MASK in scrubbed


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        ("prefix_sk-proj-" + ("A" * 24), "sk-proj-" + ("A" * 24)),
        ("prefix-AKIAIOSFODNN7EXAMPLE", "AKIAIOSFODNN7EXAMPLE"),
        ("MY_N8N_API_KEY=" + ("H" * 24), "H" * 24),
        ("APP_SENTRY_AUTH_TOKEN=" + ("J" * 34), "J" * 34),
        ("MY_DD-API-KEY: " + ("a1" * 16), "a1" * 16),
    ],
    ids=["underscore-before-sk", "hyphen-before-aws", "prefixed-n8n-label", "prefixed-sentry-label", "prefixed-dd-label"],
)
def test_secrets_after_identifier_separators_and_prefixed_labels_are_masked(text: str, secret: str) -> None:
    scrubbed, changed = scrub_credentials(text)

    assert changed is True
    assert secret not in scrubbed
    assert SENSITIVE_VALUE_MASK in scrubbed


def test_mask_values_false_skips_value_pattern_masking() -> None:
    text = f"token {_SEEDED_CREDENTIAL}"

    scrubbed, changed = scrub_credentials(text, mask_values=False)

    assert changed is False
    assert scrubbed == text


@pytest.mark.parametrize(
    "key",
    [
        "fernet_key",
        "license_key",
        "hmac_key",
        "webhook_key",
        "master_key",
        "service_key",
        "api_tokens",
        "refresh_tokens",
        "access_tokens",
        "client_secrets",
        "passwords",
        "secrets",
        "tokens",
        "user_tokens",
        "api_secrets",
        "db_passwords",
        "ssh_private_keys",
        "decryption_key",
    ],
    ids=[
        "fernet_key",
        "license_key",
        "hmac_key",
        "webhook_key",
        "master_key",
        "service_key",
        "api_tokens",
        "refresh_tokens",
        "access_tokens",
        "client_secrets",
        "passwords",
        "secrets",
        "tokens",
        "user_tokens",
        "api_secrets",
        "db_passwords",
        "ssh_private_keys",
        "decryption_key",
    ],
)
def test_credential_named_keys_outside_the_base_set_are_scrubbed(key: str) -> None:
    payload = {key: "opaque-value-without-a-secret-format"}

    scrubbed, changed = scrub_credentials(payload)

    assert changed is True
    assert scrubbed[key] == REDACTED_VALUE


def test_plural_credential_containers_are_scrubbed_at_every_leaf() -> None:
    payload = {
        "tokens": ["opaque-access-token", "opaque-refresh-token"],
        "ssh_private_keys": {"cert": "opaque-private-key"},
    }

    scrubbed, changed = scrub_credentials(payload)

    assert changed is True
    assert scrubbed["tokens"] == [REDACTED_VALUE, REDACTED_VALUE]
    assert scrubbed["ssh_private_keys"]["cert"] == REDACTED_VALUE


@pytest.mark.parametrize(
    "secret",
    [
        "github_pat_" + ("A" * 60),
        "AKIAIOSFODNN7EXAMPLE",
        "AIza" + ("B" * 35),
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0In0.signature",
        "glpat-" + ("c" * 20),
        "lin_api_" + ("d" * 24),
        "npm_" + ("e" * 24),
        "secret_" + ("f" * 20),
        "xapp-" + ("g" * 14),
        "xoxb-1234567890-abcdefghij",
        "sk_live_" + ("a" * 24),
        "rk_live_" + ("a" * 24),
        "u+" + ("1" * 24),
    ],
    ids=[
        "github-pat",
        "aws",
        "google",
        "jwt",
        "glpat",
        "lin-api",
        "npm",
        "secret",
        "xapp",
        "slack",
        "sk-live",
        "rk-live",
        "u-plus",
    ],
)
def test_filler_adjacent_secrets_are_masked(secret: str) -> None:
    """FAR-3421: a credential immediately preceded by an alphanumeric filler
    char (no separator) must still be masked so it cannot persist into a
    durable sink (error_detail, audit payloads, run events)."""
    for filler in ("x" * 10, "x" * 4990):
        text = filler + secret
        masked = mask_secret_values_in_text(text)
        assert secret not in masked
        assert SENSITIVE_VALUE_MASK in masked
        scrubbed = scrub_text_credentials(text)
        assert scrubbed is not None
        assert secret not in scrubbed


def test_scrub_credentials_masks_filler_adjacent_github_pat() -> None:
    secret = "github_pat_" + ("A" * 60)
    payload = {"error_detail": ("x" * 4990) + secret}

    scrubbed, changed = scrub_credentials(payload)

    assert changed is True
    assert secret not in str(scrubbed)


@pytest.mark.parametrize(
    "text",
    [
        "risk_live_assessment failed",
        "desk_live_configuration missing",
        "risk_live_dashboardsettings",
        "AttributeError: monkeyJson.value.items missing",
        "failed while reading apiKeyJson.field.name",
        "surveyJson.data.items unavailable",
    ],
    ids=[
        "risk-live-snake",
        "desk-live-snake",
        "risk-live-long-snake",
        "monkey-json-dotted",
        "api-key-json-dotted",
        "survey-json-dotted",
    ],
)
def test_clean_snake_case_and_camel_case_identifiers_are_not_redacted(text: str) -> None:
    """FAR-3421 review: unbounded non-``sk-`` masking must not over-redact
    ordinary identifiers (Stripe ``_live_`` tails, ``eyJ`` in camelCase)."""
    assert mask_secret_values_in_text(text) == text
    scrubbed = scrub_text_credentials(text)
    assert scrubbed == text
