"""Egress broker token minting, verification and container credential guard tests."""

from __future__ import annotations

import base64
import json
import logging
import os
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from farna.core import egress_broker
from farna.core.credential_issuer import assert_run_broker_token_mintable
from farna.core.egress_broker import (
    DENIAL_EXPIRED,
    DENIAL_INVALID_TOKEN,
    DENIAL_RETENTION_SECONDS,
    DENIAL_WRONG_AUDIENCE,
    DENIAL_WRONG_RUN,
    EGRESS_AUDIENCE_GENERAL,
    EGRESS_AUDIENCE_MODEL,
    EGRESS_BROKER_AUDIENCE_ENV,
    EGRESS_BROKER_TOKEN_ENV,
    ERROR_CODE_BROKER_UNAVAILABLE,
    ERROR_CODE_PROVIDER_CREDENTIAL_IN_CONTAINER,
    ERROR_CODE_TOKEN_DENIED,
    MAX_RECORDED_DENIALS,
    SEALED_EGRESS_OUTBOUND,
    SEALED_EGRESS_SELECTED,
    EgressBrokerError,
    EgressBrokerUnavailableError,
    EgressTokenBroker,
    EgressTokenDeniedError,
    EgressTokenMintDeniedError,
    ProviderCredentialLeakError,
    SealedEgressPolicy,
    assert_no_provider_credentials_in_container,
    build_container_egress_env,
    build_egress_broker_proxy_base_url,
    build_opencode_egress_config,
    collect_provider_secret_values,
    decode_context_files_for_inspection,
    default_egress_broker,
    inspect_container_for_provider_credentials,
    inspect_container_snapshot_for_provider_credentials,
    is_provider_credential_env_name,
    reset_default_egress_broker,
    resolve_egress_token_ttl,
)

_ORG_ID = "11111111-1111-1111-1111-111111111111"
_RUN_ID = "22222222-2222-2222-2222-222222222222"
_OTHER_RUN_ID = "33333333-3333-3333-3333-333333333333"
_NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
_PROVIDER_SECRET = "sk-provider-secret-value"


@pytest.fixture(autouse=True)
def _isolated_default_broker() -> Iterator[None]:
    reset_default_egress_broker()
    yield
    reset_default_egress_broker()


def _broker(**overrides: Any) -> EgressTokenBroker:
    fields: dict[str, Any] = {"signing_key": "unit-test-signing-key", "clock": lambda: _NOW}
    fields.update(overrides)
    return EgressTokenBroker(**fields)


def _deny(broker: EgressTokenBroker, token: str, *, run_id: str, audience: str, now: datetime | None = None) -> EgressTokenDeniedError:
    with pytest.raises(EgressTokenDeniedError) as exc_info:
        broker.verify_token(token, run_id=run_id, audience=audience, now=now)
    return exc_info.value


class TestTokenMinting:
    def test_minted_token_is_opaque_and_bound_to_run_audience_and_expiry(self) -> None:
        broker = _broker()
        issued = broker.mint_token(
            run_id=_RUN_ID,
            audience=EGRESS_AUDIENCE_MODEL,
            org_id=_ORG_ID,
            ttl_seconds=120,
            host_credentials={"OPENAI_API_KEY": _PROVIDER_SECRET},
        )

        assert issued.token.startswith("fecb1_")
        assert _RUN_ID not in issued.token
        assert _ORG_ID not in issued.token
        assert EGRESS_AUDIENCE_MODEL not in issued.token
        assert _PROVIDER_SECRET not in issued.token
        assert _PROVIDER_SECRET not in repr(issued)
        assert issued.expires_at == _NOW + timedelta(seconds=120)

        claims = broker.verify_token(
            issued.token,
            run_id=_RUN_ID,
            audience=EGRESS_AUDIENCE_MODEL,
            now=_NOW + timedelta(seconds=60),
        )
        assert claims.token_id == issued.token_id
        assert claims.run_id == _RUN_ID
        assert claims.audience == EGRESS_AUDIENCE_MODEL
        assert claims.org_id == _ORG_ID
        assert claims.expires_at == issued.expires_at

        repeated = broker.verify_token(issued.token, run_id=_RUN_ID, audience=EGRESS_AUDIENCE_MODEL, now=_NOW + timedelta(seconds=61))
        assert repeated.token_id == issued.token_id
        assert not broker._denials

    def test_provider_credentials_stay_host_side_only(self) -> None:
        broker = _broker()
        env = build_container_egress_env(
            run_id=_RUN_ID,
            org_id=_ORG_ID,
            ttl_seconds=300,
            provider_credentials={"OPENAI_API_KEY": _PROVIDER_SECRET},
            broker=broker,
            now=_NOW,
        )

        assert set(env) == {EGRESS_BROKER_TOKEN_ENV, EGRESS_BROKER_AUDIENCE_ENV}
        assert env[EGRESS_BROKER_AUDIENCE_ENV] == EGRESS_AUDIENCE_MODEL
        assert _PROVIDER_SECRET not in env[EGRESS_BROKER_TOKEN_ENV]
        assert all(_PROVIDER_SECRET not in value for value in env.values())
        host_credentials = broker.resolve_host_credentials(
            env[EGRESS_BROKER_TOKEN_ENV],
            run_id=_RUN_ID,
            audience=EGRESS_AUDIENCE_MODEL,
            now=_NOW + timedelta(seconds=10),
        )
        assert host_credentials == {"OPENAI_API_KEY": _PROVIDER_SECRET}

    def test_token_without_org_or_host_credentials_verifies_with_empty_host_lookup(self) -> None:
        broker = _broker()
        issued = broker.mint_token(run_id=_RUN_ID, audience="custom-audience", now=datetime(2026, 1, 2, 3, 4, 5))

        claims = broker.verify_token(issued.token, run_id=_RUN_ID, audience="custom-audience", now=_NOW)
        assert claims.org_id is None
        assert claims.audience == "custom-audience"
        assert claims.host_credentials_expected is False
        assert not broker.resolve_host_credentials(issued.token, run_id=_RUN_ID, audience="custom-audience", now=_NOW)

    def test_build_container_egress_env_uses_default_broker(self) -> None:
        env = build_container_egress_env(run_id=_RUN_ID, org_id=_ORG_ID)

        assert EGRESS_BROKER_TOKEN_ENV in env
        assert env[EGRESS_BROKER_AUDIENCE_ENV] == EGRESS_AUDIENCE_MODEL
        first = default_egress_broker()
        second = default_egress_broker()
        assert first is second

    def test_mint_rejects_missing_and_invalid_arguments(self) -> None:
        broker = _broker()
        with pytest.raises(ValueError, match="run_id is required"):
            broker.mint_token(run_id=None)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="run_id must not be empty"):
            broker.mint_token(run_id="   ")
        with pytest.raises(ValueError, match="audience must not be empty"):
            broker.mint_token(run_id=_RUN_ID, audience="")

    @pytest.mark.parametrize("ttl", [0, -5, True, 86701, "300"])
    def test_mint_rejects_out_of_range_or_non_integer_ttl(self, ttl: Any) -> None:
        broker = _broker()
        with pytest.raises(ValueError, match="ttl_seconds must be an integer"):
            broker.mint_token(run_id=_RUN_ID, ttl_seconds=ttl)

    def test_ttl_resolution_covers_timeout_boundaries(self) -> None:
        assert resolve_egress_token_ttl(None) == 900
        assert resolve_egress_token_ttl(True) == 900
        assert resolve_egress_token_ttl("not-an-int") == 900
        assert resolve_egress_token_ttl(0) == 900
        assert resolve_egress_token_ttl(60) == 900
        assert resolve_egress_token_ttl(1200) == 1500
        assert resolve_egress_token_ttl(7200) == 7500
        assert resolve_egress_token_ttl(9999) == 10299
        assert resolve_egress_token_ttl(86400) == 86700

    def test_endpoint_profile_is_sealed_normalised_and_verified(self) -> None:
        broker = _broker()
        issued = broker.mint_token(
            run_id=_RUN_ID,
            audience=EGRESS_AUDIENCE_MODEL,
            org_id=_ORG_ID,
            host_credentials={"OPENCODE_API_KEY": _PROVIDER_SECRET},
            endpoint_profile={"profile": "gateway", "base_url": "http://127.0.0.1:8080/"},
        )

        claims = broker.verify_token(issued.token, run_id=_RUN_ID, audience=EGRESS_AUDIENCE_MODEL, now=_NOW)
        assert claims.endpoint_profile == {"profile": "gateway", "base_url": "http://127.0.0.1:8080"}
        assert "127.0.0.1" not in repr(claims)

    def test_build_container_egress_env_seals_endpoint_profile_in_the_token(self) -> None:
        broker = _broker()
        env = build_container_egress_env(
            run_id=_RUN_ID,
            org_id=_ORG_ID,
            ttl_seconds=300,
            provider_credentials={"OPENAI_API_KEY": _PROVIDER_SECRET},
            endpoint_profile={"profile": "direct_provider", "provider": "OpenAI"},
            broker=broker,
            now=_NOW,
        )

        claims = broker.verify_token(env[EGRESS_BROKER_TOKEN_ENV], run_id=_RUN_ID, audience=EGRESS_AUDIENCE_MODEL, now=_NOW)
        assert claims.endpoint_profile == {
            "profile": "direct_provider",
            "provider": "openai",
            "base_url": "https://api.openai.com/v1",
        }

    def test_mint_rejects_invalid_endpoint_profile_configuration(self) -> None:
        broker = _broker()
        with pytest.raises(ValueError, match=r"endpoint_profile\.invalid_endpoint"):
            broker.mint_token(
                run_id=_RUN_ID,
                audience=EGRESS_AUDIENCE_MODEL,
                endpoint_profile={"profile": "gateway", "base_url": "http://example.com"},
            )
        with pytest.raises(ValueError, match=r"endpoint_profile\.unknown_profile"):
            broker.mint_token(run_id=_RUN_ID, audience=EGRESS_AUDIENCE_MODEL, endpoint_profile={"profile": "mystery"})

    @pytest.mark.parametrize(
        "endpoint_profile_claim",
        [
            pytest.param({"profile": "gateway", "base_url": "http://example.com"}, id="invalid-url"),
            pytest.param({"profile": "mystery"}, id="unknown-profile"),
            pytest.param(["not-a-mapping"], id="non-mapping"),
        ],
    )
    def test_encrypted_payload_with_invalid_endpoint_profile_claim_is_denied(self, endpoint_profile_claim: Any) -> None:
        broker = _broker()
        payload = {
            "v": 1,
            "jti": "token-id",
            "rid": _RUN_ID,
            "aud": EGRESS_AUDIENCE_MODEL,
            "org": _ORG_ID,
            "hcr": False,
            "iat": _NOW.timestamp(),
            "exp": (_NOW + timedelta(seconds=60)).timestamp(),
            "epr": endpoint_profile_claim,
        }
        token = "fecb1_" + broker._fernet().encrypt(json.dumps(payload).encode("utf-8")).decode("ascii")

        exc = _deny(broker, token, run_id=_RUN_ID, audience=EGRESS_AUDIENCE_MODEL)
        assert exc.reason == DENIAL_INVALID_TOKEN


class TestTokenDenials:
    def _assert_recorded(
        self,
        broker: EgressTokenBroker,
        *,
        reason: str,
        expected_run: str,
        expected_audience: str,
        occurred_at: datetime = _NOW,
    ) -> None:
        assert len(broker._denials) == 1
        denial = broker._denials[0]
        assert denial.reason == reason
        assert denial.expected_run_id == expected_run
        assert denial.expected_audience == expected_audience
        assert len(denial.token_hash) == 64
        assert denial.occurred_at == occurred_at

    def test_token_replay_from_another_run_is_denied_and_recorded(self, caplog: pytest.LogCaptureFixture) -> None:
        broker = _broker()
        issued = broker.mint_token(run_id=_OTHER_RUN_ID, audience=EGRESS_AUDIENCE_MODEL, org_id=_ORG_ID)
        with (
            caplog.at_level(logging.WARNING, logger="farna.core.egress_broker"),
            patch.object(egress_broker, "record_broker_token_denied") as metric,
        ):
            exc = _deny(broker, issued.token, run_id=_RUN_ID, audience=EGRESS_AUDIENCE_MODEL)

        assert exc.reason == DENIAL_WRONG_RUN
        assert exc.error_code == ERROR_CODE_TOKEN_DENIED
        assert exc.denial.presented_run_id == _OTHER_RUN_ID
        self._assert_recorded(broker, reason=DENIAL_WRONG_RUN, expected_run=_RUN_ID, expected_audience=EGRESS_AUDIENCE_MODEL)
        metric.assert_called_once_with(DENIAL_WRONG_RUN)
        assert "egress_broker.token_denied" in caplog.messages
        assert issued.token not in caplog.text
        assert _PROVIDER_SECRET not in repr(exc.denial)

    def test_token_replay_from_wrong_audience_is_denied_and_recorded(self, caplog: pytest.LogCaptureFixture) -> None:
        broker = _broker()
        issued = broker.mint_token(run_id=_RUN_ID, audience="model-egress", org_id=_ORG_ID)
        with (
            caplog.at_level(logging.WARNING, logger="farna.core.egress_broker"),
            patch.object(egress_broker, "record_broker_token_denied") as metric,
        ):
            exc = _deny(broker, issued.token, run_id=_RUN_ID, audience="general-egress")

        assert exc.reason == DENIAL_WRONG_AUDIENCE
        assert exc.denial.presented_audience == "model-egress"
        self._assert_recorded(broker, reason=DENIAL_WRONG_AUDIENCE, expected_run=_RUN_ID, expected_audience="general-egress")
        metric.assert_called_once_with(DENIAL_WRONG_AUDIENCE)
        assert "egress_broker.token_denied" in caplog.messages
        assert issued.token not in caplog.text

    def test_token_after_expiry_is_denied_and_recorded(self, caplog: pytest.LogCaptureFixture) -> None:
        broker = _broker()
        issued = broker.mint_token(run_id=_RUN_ID, audience=EGRESS_AUDIENCE_MODEL, org_id=_ORG_ID, ttl_seconds=30)
        with (
            caplog.at_level(logging.WARNING, logger="farna.core.egress_broker"),
            patch.object(egress_broker, "record_broker_token_denied") as metric,
        ):
            exc = _deny(broker, issued.token, run_id=_RUN_ID, audience=EGRESS_AUDIENCE_MODEL, now=_NOW + timedelta(seconds=30))

        assert exc.reason == DENIAL_EXPIRED
        self._assert_recorded(
            broker,
            reason=DENIAL_EXPIRED,
            expected_run=_RUN_ID,
            expected_audience=EGRESS_AUDIENCE_MODEL,
            occurred_at=_NOW + timedelta(seconds=30),
        )
        metric.assert_called_once_with(DENIAL_EXPIRED)
        assert "egress_broker.token_denied" in caplog.messages
        assert issued.token not in caplog.text

    @pytest.mark.parametrize(
        "token",
        [
            pytest.param("not-a-broker-token", id="wrong-prefix"),
            pytest.param("fecb1_@@@not-base64", id="invalid-charset"),
            pytest.param("fecb1_AAAA", id="invalid-ciphertext"),
            pytest.param("", id="empty"),
        ],
    )
    def test_invalid_token_is_denied_and_recorded(self, token: str) -> None:
        broker = _broker()
        exc = _deny(broker, token, run_id=_RUN_ID, audience=EGRESS_AUDIENCE_MODEL)

        assert exc.reason == DENIAL_INVALID_TOKEN
        assert exc.denial.presented_run_id is None
        assert len(broker._denials) == 1

    def test_non_string_token_is_denied_and_recorded(self) -> None:
        broker = _broker()
        exc = _deny(broker, None, run_id=_RUN_ID, audience=EGRESS_AUDIENCE_MODEL)  # type: ignore[arg-type]

        assert exc.reason == DENIAL_INVALID_TOKEN
        assert len(broker._denials) == 1

    def test_tampered_token_is_denied_and_recorded(self) -> None:
        broker = _broker()
        issued = broker.mint_token(run_id=_RUN_ID, audience=EGRESS_AUDIENCE_MODEL)
        tampered = issued.token + "A"
        exc = _deny(broker, tampered, run_id=_RUN_ID, audience=EGRESS_AUDIENCE_MODEL)

        assert exc.reason == DENIAL_INVALID_TOKEN
        assert len(broker._denials) == 1

    @pytest.mark.parametrize(
        "raw_payload",
        [
            pytest.param(b"\xff\xfe", id="invalid-utf8"),
            pytest.param(b"not-json", id="invalid-json"),
            pytest.param(b'["not-an-object"]', id="non-object-json"),
        ],
    )
    def test_malformed_encrypted_payload_is_rejected_as_invalid_token(self, raw_payload: bytes) -> None:
        broker = _broker()
        token = "fecb1_" + broker._fernet().encrypt(raw_payload).decode("ascii")

        assert broker._decrypt_payload(token) is None
        exc = _deny(broker, token, run_id=_RUN_ID, audience=EGRESS_AUDIENCE_MODEL)
        assert exc.reason == DENIAL_INVALID_TOKEN

    @pytest.mark.parametrize(
        "raw_payload",
        [
            pytest.param(b'{"v": 2, "jti": "x", "rid": "r", "aud": "a", "iat": 1, "exp": 2}', id="wrong-version"),
            pytest.param(b'{"v": 1, "jti": "x", "rid": "r", "aud": "a", "iat": true, "exp": 2}', id="boolean-timestamp"),
            pytest.param(b'{"v": 1, "jti": 4, "rid": "r", "aud": "a", "iat": 1, "exp": 2}', id="non-string-jti"),
            pytest.param(b'{"v": 1, "jti": "x", "rid": "r", "aud": "a", "iat": 1, "exp": 2, "hcr": "yes"}', id="non-boolean-hcr"),
            pytest.param(b'{"v": 1, "jti": "x", "rid": "r", "aud": "a", "iat": 1, "exp": 2, "hcr": true, "hcred": {"OPENAI_API_KEY": 5}}', id="non-string-host-credential"),
            pytest.param(b'{"v": 1, "jti": "x", "rid": "r", "aud": "a", "iat": 1, "exp": 2, "hcr": false, "hcred": {"OPENAI_API_KEY": "x"}}', id="hcr-false-with-credentials"),
            pytest.param(b'{"v": 1, "jti": "x", "rid": "r", "aud": "a", "iat": 1}', id="missing-expiry"),
        ],
    )
    def test_encrypted_payload_with_bad_claims_is_denied(self, raw_payload: bytes) -> None:
        broker = _broker()
        token = "fecb1_" + broker._fernet().encrypt(raw_payload).decode("ascii")

        assert isinstance(broker._decrypt_payload(token), dict)
        exc = _deny(broker, token, run_id=_RUN_ID, audience=EGRESS_AUDIENCE_MODEL)
        assert exc.reason == DENIAL_INVALID_TOKEN

    def test_denial_sink_receives_denial_and_failure_is_swallowed(self, caplog: pytest.LogCaptureFixture) -> None:
        seen = []
        broker = _broker(denial_sink=seen.append)
        issued = broker.mint_token(run_id=_OTHER_RUN_ID, audience=EGRESS_AUDIENCE_MODEL)
        _deny(broker, issued.token, run_id=_RUN_ID, audience=EGRESS_AUDIENCE_MODEL)
        assert len(seen) == 1
        assert seen[0].reason == DENIAL_WRONG_RUN

        def _boom(_denial: Any) -> None:
            raise RuntimeError("sink failed")

        failing = _broker(denial_sink=_boom)
        with caplog.at_level(logging.ERROR, logger="farna.core.egress_broker"):
            exc = _deny(failing, issued.token, run_id=_RUN_ID, audience=EGRESS_AUDIENCE_MODEL)
        assert exc.reason == DENIAL_WRONG_RUN
        assert len(failing._denials) == 1
        assert "egress_broker.denial_sink_failed" in caplog.messages


class TestTokenHostSideState:
    def test_host_credentials_resolve_across_broker_instances_and_after_restart(self) -> None:
        minting_broker = _broker()
        issued = minting_broker.mint_token(
            run_id=_RUN_ID,
            audience=EGRESS_AUDIENCE_MODEL,
            host_credentials={"OPENAI_API_KEY": _PROVIDER_SECRET},
        )
        fresh_broker = EgressTokenBroker(signing_key="unit-test-signing-key", clock=lambda: _NOW)

        resolved = fresh_broker.resolve_host_credentials(
            issued.token,
            run_id=_RUN_ID,
            audience=EGRESS_AUDIENCE_MODEL,
            now=_NOW + timedelta(seconds=10),
        )

        assert resolved == {"OPENAI_API_KEY": _PROVIDER_SECRET}
        assert _PROVIDER_SECRET not in repr(
            fresh_broker.verify_token(issued.token, run_id=_RUN_ID, audience=EGRESS_AUDIENCE_MODEL, now=_NOW),
        )

    def test_token_minted_by_one_broker_is_denied_by_another_signing_key(self) -> None:
        issued = _broker().mint_token(run_id=_RUN_ID, audience=EGRESS_AUDIENCE_MODEL, host_credentials={"OPENAI_API_KEY": _PROVIDER_SECRET})
        other = EgressTokenBroker(signing_key="a-different-signing-key", clock=lambda: _NOW)

        exc = _deny(other, issued.token, run_id=_RUN_ID, audience=EGRESS_AUDIENCE_MODEL)
        assert exc.reason == DENIAL_INVALID_TOKEN
        assert len(other._denials) == 1

    def test_expired_token_cannot_resolve_host_credentials(self) -> None:
        broker = _broker()
        issued = broker.mint_token(
            run_id=_RUN_ID,
            audience=EGRESS_AUDIENCE_MODEL,
            ttl_seconds=10,
            host_credentials={"OPENAI_API_KEY": _PROVIDER_SECRET},
        )

        with pytest.raises(EgressTokenDeniedError) as exc_info:
            broker.resolve_host_credentials(
                issued.token,
                run_id=_RUN_ID,
                audience=EGRESS_AUDIENCE_MODEL,
                now=_NOW + timedelta(seconds=11),
            )

        assert exc_info.value.reason == DENIAL_EXPIRED

    def test_host_credentials_expected_missing_fails_closed(self) -> None:
        broker = _broker()
        payload = {
            "v": 1,
            "jti": "token-id",
            "rid": _RUN_ID,
            "aud": EGRESS_AUDIENCE_MODEL,
            "org": None,
            "hcr": True,
            "iat": _NOW.timestamp(),
            "exp": (_NOW + timedelta(seconds=60)).timestamp(),
        }
        token = "fecb1_" + broker._fernet().encrypt(json.dumps(payload).encode("utf-8")).decode("ascii")

        exc = _deny(broker, token, run_id=_RUN_ID, audience=EGRESS_AUDIENCE_MODEL)
        assert exc.reason == DENIAL_INVALID_TOKEN

    def test_minting_prunes_previously_expired_token_but_still_denies_it(self) -> None:
        broker = _broker()
        old = broker.mint_token(run_id=_RUN_ID, audience=EGRESS_AUDIENCE_MODEL, ttl_seconds=10, host_credentials={"OPENAI_API_KEY": _PROVIDER_SECRET})
        broker.mint_token(run_id=_RUN_ID, audience=EGRESS_AUDIENCE_MODEL, ttl_seconds=10, now=_NOW + timedelta(seconds=20))

        exc = _deny(broker, old.token, run_id=_RUN_ID, audience=EGRESS_AUDIENCE_MODEL, now=_NOW + timedelta(seconds=20))
        assert exc.reason == DENIAL_EXPIRED

    def test_denial_ledger_is_bounded_and_expires(self) -> None:
        broker = _broker()
        issued = broker.mint_token(run_id=_OTHER_RUN_ID, audience=EGRESS_AUDIENCE_MODEL)
        for _ in range(MAX_RECORDED_DENIALS + 5):
            _deny(broker, issued.token, run_id=_RUN_ID, audience=EGRESS_AUDIENCE_MODEL)

        assert len(broker._denials) == MAX_RECORDED_DENIALS
        assert broker.prune_expired(_NOW + timedelta(seconds=DENIAL_RETENTION_SECONDS + 1)) == MAX_RECORDED_DENIALS
        assert not broker._denials

    def test_build_container_egress_env_fails_closed_when_broker_loses_host_binding(self) -> None:
        class _UnboundBroker(EgressTokenBroker):
            def resolve_host_credentials(self, token: str, *, run_id: object, audience: str, now: object = None) -> dict[str, str]:
                return {}

        broker = _UnboundBroker(signing_key="unit-test-signing-key", clock=lambda: _NOW)
        with pytest.raises(EgressBrokerUnavailableError, match="host credential binding is unavailable"):
            build_container_egress_env(
                run_id=_RUN_ID,
                provider_credentials={"OPENAI_API_KEY": _PROVIDER_SECRET},
                broker=broker,
                now=_NOW,
            )


class TestProxyHelpers:
    def test_proxy_base_url_is_run_scoped_and_quoted(self) -> None:
        assert build_egress_broker_proxy_base_url(_RUN_ID, "https://control.example.com/") == f"https://control.example.com/api/v1/egress/broker/{_RUN_ID}/proxy"
        assert build_egress_broker_proxy_base_url("run/with space", "http://localhost:8000") == "http://localhost:8000/api/v1/egress/broker/run%2Fwith%20space/proxy"
        with pytest.raises(ValueError, match="run_id must not be empty"):
            build_egress_broker_proxy_base_url("   ", "http://localhost:8000")

    def test_opencode_config_routes_provider_at_broker_and_preserves_existing_content(self) -> None:
        rendered = build_opencode_egress_config(
            broker_proxy_base_url="http://broker.local/api/v1/egress/broker/r1/proxy",
            token="fecb1_opaque",
            existing_content=json.dumps({"model": "opencode-go/demo", "provider": {"other": {"npm": "pkg"}}}),
        )
        parsed = json.loads(rendered)

        assert parsed["model"] == "opencode-go/demo"
        assert parsed["provider"]["other"] == {"npm": "pkg"}
        for provider_id in ("opencode-go", "opencode"):
            options = parsed["provider"][provider_id]["options"]
            assert options["baseURL"] == "http://broker.local/api/v1/egress/broker/r1/proxy/OPENCODE_API_KEY/v1"
            assert options["apiKey"] == "fecb1_opaque"

        default_rendered = json.loads(build_opencode_egress_config(broker_proxy_base_url="http://broker.local/proxy", token="tok", existing_content="not-json"))
        assert default_rendered["provider"]["opencode-go"]["options"]["apiKey"] == "tok"
        assert json.loads(build_opencode_egress_config(broker_proxy_base_url="http://b/proxy", token="t"))["provider"]["opencode"]["options"]["baseURL"] == "http://b/proxy/OPENCODE_API_KEY/v1"

        existing_provider_config = json.dumps(
            {
                "provider": {
                    "opencode-go": {"options": {"baseURL": "old", "extra": "kept"}},
                    "opencode": {"options": {"apiKey": ""}},
                }
            }
        )
        overlaid = json.loads(build_opencode_egress_config(broker_proxy_base_url="http://b/proxy", token="new-token", existing_content=existing_provider_config))
        assert overlaid["provider"]["opencode-go"]["options"] == {"baseURL": "http://b/proxy/OPENCODE_API_KEY/v1", "extra": "kept", "apiKey": "new-token"}
        assert overlaid["provider"]["opencode"]["options"]["apiKey"] == "new-token"

        openai_only = json.loads(
            build_opencode_egress_config(
                broker_proxy_base_url="http://b/proxy",
                token="tok",
                credential_env_names=["OPENAI_API_KEY"],
            )
        )
        assert set(openai_only["provider"]) == {"openai"}
        assert openai_only["provider"]["openai"]["options"]["baseURL"] == "http://b/proxy/OPENAI_API_KEY/v1"

        multi = json.loads(
            build_opencode_egress_config(
                broker_proxy_base_url="http://b/proxy",
                token="tok",
                credential_env_names=["OPENAI_API_KEY", "ANTHROPIC_API_KEY"],
            )
        )
        assert set(multi["provider"]) == {"openai", "anthropic"}
        assert multi["provider"]["openai"]["options"]["baseURL"] == "http://b/proxy/OPENAI_API_KEY/v1"
        assert multi["provider"]["anthropic"]["options"]["baseURL"] == "http://b/proxy/ANTHROPIC_API_KEY/v1"

    def test_opencode_config_rejects_foreign_provider_api_keys_and_allows_broker_token(self) -> None:
        existing = json.dumps({"provider": {"unmatched": {"options": {"apiKey": "foreign-provider-key"}}}})
        with pytest.raises(ProviderCredentialLeakError, match="configuration") as exc_info:
            build_opencode_egress_config(
                broker_proxy_base_url="http://b/proxy",
                token="broker-token",
                existing_content=existing,
                credential_env_names=["OPENAI_API_KEY"],
            )
        assert any(finding.kind == "provider_api_key" for finding in exc_info.value.findings)

        for non_credential in (None, "", "broker-token"):
            existing_ok = json.dumps({"provider": {"unmatched": {"options": {"apiKey": non_credential}}}})
            rendered = json.loads(
                build_opencode_egress_config(
                    broker_proxy_base_url="http://b/proxy",
                    token="broker-token",
                    existing_content=existing_ok,
                    credential_env_names=["OPENAI_API_KEY"],
                )
            )
            assert rendered["provider"]["unmatched"]["options"]["apiKey"] == non_credential

        shapes = json.dumps(
            {
                "provider": {
                    "bad-entry": "not-a-mapping",
                    "bad-options": {"options": "not-a-mapping"},
                    "no-api-key": {"options": {"baseURL": "kept"}},
                }
            }
        )
        rendered_shapes = json.loads(
            build_opencode_egress_config(
                broker_proxy_base_url="http://b/proxy",
                token="broker-token",
                existing_content=shapes,
                credential_env_names=["OPENAI_API_KEY"],
            )
        )
        assert rendered_shapes["provider"]["no-api-key"]["options"] == {"baseURL": "kept"}

        with pytest.raises(ProviderCredentialLeakError):
            build_opencode_egress_config(
                broker_proxy_base_url="http://b/proxy",
                token="broker-token",
                existing_content=json.dumps({"provider": {"unmatched": {"options": {"apiKey": 123}}}}),
            )


class TestResolveBrokerBaseUrl:
    def test_explicit_setting_overrides_public_url(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from types import SimpleNamespace

        from farna.core import egress_broker as module

        monkeypatch.setattr("farna.settings.get_settings", lambda: SimpleNamespace(egress_broker_url="http://localhost:9000", public_url="http://localhost:8000"))
        assert module.resolve_egress_broker_base_url("e2b") == "http://localhost:9000"
        assert module.resolve_egress_broker_base_url("runner_docker") == "http://localhost:9000"

    def test_unmediated_docker_ignores_the_mediated_broker_origin(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from types import SimpleNamespace

        from farna.core import egress_broker as module

        monkeypatch.setenv("FARNA_CONTROL_EGRESS_MEDIATION", "unmediated")
        monkeypatch.setenv("FARNA_CONTROL_EGRESS_BROKER_URL_DOCKER", "http://backend:8000")
        monkeypatch.setattr(
            "farna.settings.get_settings",
            lambda: SimpleNamespace(egress_broker_url="", public_url="https://control.example.com"),
        )
        assert module.resolve_egress_broker_base_url("runner_docker") == "https://control.example.com"

    def test_docker_specific_override_does_not_leak_to_other_providers(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from types import SimpleNamespace

        from farna.core import egress_broker as module

        monkeypatch.setenv("FARNA_CONTROL_EGRESS_BROKER_URL_DOCKER", "http://backend:8000")
        monkeypatch.setattr(
            "farna.settings.get_settings",
            lambda: SimpleNamespace(egress_broker_url="", public_url="https://control.example.com"),
        )
        assert module.resolve_egress_broker_base_url("runner_docker") == "http://backend:8000"
        assert module.resolve_egress_broker_base_url("e2b") == "https://control.example.com"
        assert module.resolve_egress_broker_base_url("kubernetes") == "https://control.example.com"

    def test_docker_loopback_public_url_rewrites_to_host_gateway(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from types import SimpleNamespace

        from farna.core import egress_broker as module

        monkeypatch.setattr("farna.settings.get_settings", lambda: SimpleNamespace(egress_broker_url="", public_url="http://localhost:8000"))
        assert module.resolve_egress_broker_base_url("runner_docker") == "http://host.docker.internal:8000"

    def test_remote_loopback_public_url_keeps_value_and_warns(self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
        import logging
        from types import SimpleNamespace

        from farna.core import egress_broker as module

        monkeypatch.setattr("farna.settings.get_settings", lambda: SimpleNamespace(egress_broker_url="", public_url="http://localhost:8000"))
        with caplog.at_level(logging.WARNING, logger="farna.core.egress_broker"):
            resolved = module.resolve_egress_broker_base_url("e2b")
        assert resolved == "http://localhost:8000"
        assert "egress_broker.unreachable_public_url" in caplog.messages

    def test_loopback_public_url_is_kept_for_other_providers(self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
        import logging
        from types import SimpleNamespace

        from farna.core import egress_broker as module

        monkeypatch.setattr("farna.settings.get_settings", lambda: SimpleNamespace(egress_broker_url="", public_url="http://localhost:8000"))
        with caplog.at_level(logging.WARNING, logger="farna.core.egress_broker"):
            resolved = module.resolve_egress_broker_base_url("filesystem")
        assert resolved == "http://localhost:8000"
        assert "egress_broker.unreachable_public_url" not in caplog.messages

    def test_remote_public_url_is_kept_for_docker(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from types import SimpleNamespace

        from farna.core import egress_broker as module

        monkeypatch.setattr("farna.settings.get_settings", lambda: SimpleNamespace(egress_broker_url="", public_url="https://control.example.com/"))
        assert module.resolve_egress_broker_base_url("runner_docker") == "https://control.example.com"

    def test_settings_failure_falls_back_to_env_and_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from farna.core import egress_broker as module

        def raise_unavailable() -> None:
            raise RuntimeError("settings unavailable")

        monkeypatch.setattr("farna.settings.get_settings", raise_unavailable)
        monkeypatch.setenv("FARNA_CONTROL_PUBLIC_URL", "https://env.example.com/")
        assert module.resolve_egress_broker_base_url("e2b") == "https://env.example.com"

        monkeypatch.delenv("FARNA_CONTROL_PUBLIC_URL")
        assert module.resolve_egress_broker_base_url("filesystem") == "http://localhost:8000"


class TestBrokerUnavailable:
    def test_blank_signing_key_raises_unavailable(self) -> None:
        broker = EgressTokenBroker(signing_key="   ")
        with pytest.raises(EgressBrokerUnavailableError) as exc_info:
            broker.mint_token(run_id=_RUN_ID)
        assert exc_info.value.error_code == ERROR_CODE_BROKER_UNAVAILABLE

    def test_settings_failure_raises_unavailable_when_env_has_no_key(self) -> None:
        broker = _broker(signing_key=None)
        with (
            patch.dict(os.environ, {}, clear=True),
            patch("farna.settings.get_settings", side_effect=RuntimeError("settings unavailable")),
            pytest.raises(EgressBrokerUnavailableError, match="signing key is not configured"),
        ):
            broker.mint_token(run_id=_RUN_ID)

    def test_settings_missing_attribute_falls_back_to_fernet_env(self) -> None:
        broker = _broker(signing_key=None)
        with (
            patch.dict(os.environ, {"FERNET_KEY": "env-fallback-key"}, clear=True),
            patch("farna.settings.get_settings", return_value=SimpleNamespace()),
        ):
            issued = broker.mint_token(run_id=_RUN_ID)
            claims = broker.verify_token(issued.token, run_id=_RUN_ID, audience=EGRESS_AUDIENCE_MODEL)
        assert claims.run_id == _RUN_ID

    def test_blank_settings_key_raises_unavailable(self) -> None:
        broker = _broker(signing_key=None)
        with (
            patch.dict(os.environ, {"FERNET_KEY": "env-must-not-mask-blank"}, clear=True),
            patch("farna.settings.get_settings", return_value=SimpleNamespace(fernet_key="")),
            pytest.raises(EgressBrokerUnavailableError, match="signing key is not configured"),
        ):
            broker._fernet()

    def test_decrypt_falls_back_to_previous_fernet_key_during_rotation(self) -> None:
        old_key = "old-fernet-key"
        new_key = "new-fernet-key"
        with patch("farna.settings.get_settings", return_value=SimpleNamespace(fernet_key=old_key, fernet_key_old="")):
            old_broker = EgressTokenBroker(clock=lambda: _NOW)
            issued = old_broker.mint_token(run_id=_RUN_ID, audience=EGRESS_AUDIENCE_MODEL)
        with patch("farna.settings.get_settings", return_value=SimpleNamespace(fernet_key=new_key, fernet_key_old=old_key)):
            rotated = EgressTokenBroker(clock=lambda: _NOW)
            claims = rotated.verify_token(issued.token, run_id=_RUN_ID, audience=EGRESS_AUDIENCE_MODEL, now=_NOW)
            issued_new = rotated.mint_token(run_id=_RUN_ID, audience=EGRESS_AUDIENCE_MODEL)
        assert claims.run_id == _RUN_ID

        old_denied = _deny(old_broker, issued_new.token, run_id=_RUN_ID, audience=EGRESS_AUDIENCE_MODEL)
        assert old_denied.reason == DENIAL_INVALID_TOKEN
        tampered = _deny(rotated, issued.token + "A", run_id=_RUN_ID, audience=EGRESS_AUDIENCE_MODEL)
        assert tampered.reason == DENIAL_INVALID_TOKEN

    def test_base_error_defaults_and_override(self) -> None:
        default = EgressBrokerError("failure")
        custom = EgressBrokerError("failure", error_code="egress.custom")
        assert default.error_code == "egress.broker_error"
        assert custom.error_code == "egress.custom"


class TestCredentialGuard:
    def test_provider_env_name_classification(self) -> None:
        assert is_provider_credential_env_name("OPENAI_API_KEY")
        assert is_provider_credential_env_name("OPENAI_EXTRA_API_KEY")
        assert is_provider_credential_env_name("PROVIDER_API_KEY")
        assert is_provider_credential_env_name("FARNA_CONTROL_OPENCODE_API_KEY")
        assert not is_provider_credential_env_name("some_custom_api_key")
        assert not is_provider_credential_env_name("CUSTOM_APIKEY")
        assert not is_provider_credential_env_name("LINEAR_API_KEY")
        assert not is_provider_credential_env_name("TAVILY_API_KEY")
        assert not is_provider_credential_env_name("FARNA_CONTROL_API_KEY")
        assert not is_provider_credential_env_name("FARNA_CONTROL_EGRESS_BROKER_TOKEN")
        assert not is_provider_credential_env_name("GITHUB_TOKEN")
        assert not is_provider_credential_env_name("PATH")
        assert not is_provider_credential_env_name("")
        assert not is_provider_credential_env_name(None)
        assert not is_provider_credential_env_name(123)  # type: ignore[arg-type]

    def test_collect_provider_secret_values_deduplicates_and_skips_empty(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("FARNA_CONTROL_OPENCODE_API_KEY", "host-opencode-key")
        values = collect_provider_secret_values(
            {"OPENAI_API_KEY": "provider-secret", "ANTHROPIC_API_KEY": "provider-secret", "EMPTY": ""},
        )
        assert values == ("provider-secret", "host-opencode-key")
        assert collect_provider_secret_values({"OPENAI_API_KEY": "x"}, include_host_opencode=False) == ("x",)
        monkeypatch.setenv("FARNA_CONTROL_OPENCODE_API_KEY", "")
        assert not collect_provider_secret_values(None)

    def test_clean_container_surfaces_produce_no_findings(self) -> None:
        findings = inspect_container_for_provider_credentials(
            environment={
                "FARNA_CONTROL_EGRESS_BROKER_TOKEN": "opaque-token",
                "FARNA_CONTROL_EGRESS_BROKER_AUDIENCE": "model-egress",
                "FARNA_CONTROL_API_KEY": "mk_run_key",
                "GITHUB_TOKEN": "ghp-token",
                "NODE_VAR": "value",
            },
            files={"/home/user/input.json": '{"task": "build"}', "/home/user/note.md": "GITHUB_TOKEN: present"},
            configuration={"labels": {"run": "abc"}, "image": "runner:latest"},
            secret_values=[_PROVIDER_SECRET, "", None],  # type: ignore[list-item]
        )

        assert not findings
        assert_no_provider_credentials_in_container(environment={"NODE_VAR": "value"}, files={}, configuration={"ok": True})

    def test_provider_key_in_environment_is_found_by_name_and_value(self) -> None:
        findings = inspect_container_for_provider_credentials(
            environment={
                "OPENAI_API_KEY": "seed",
                "NEUTRAL": f"prefix-{_PROVIDER_SECRET}-suffix",
                "EMPTY": None,
            },
            secret_values=[_PROVIDER_SECRET],
        )

        sources = {(finding.surface, finding.source, finding.kind) for finding in findings}
        assert ("environment", "OPENAI_API_KEY", "env_name") in sources
        assert ("environment", "NEUTRAL", "secret_value") in sources

    def test_opencode_config_in_environment_rejects_foreign_api_key_but_allows_broker_token(self) -> None:
        foreign_env = {
            "OPENCODE_CONFIG_CONTENT": json.dumps(
                {
                    "provider": {
                        "unmatched": {"options": {"apiKey": "foreign-provider-key"}},
                        "bad-entry": "not-a-mapping",
                        "bad-options": {"options": "not-a-mapping"},
                        "empty": {"options": {"apiKey": None}},
                    }
                }
            )
        }
        findings = inspect_container_for_provider_credentials(environment=foreign_env)
        assert ("environment", "OPENCODE_CONFIG_CONTENT.provider.unmatched.options.apiKey", "provider_api_key") in {(finding.surface, finding.source, finding.kind) for finding in findings}
        with pytest.raises(ProviderCredentialLeakError, match="environment"):
            assert_no_provider_credentials_in_container(environment=foreign_env)

        broker_env = {
            EGRESS_BROKER_TOKEN_ENV: "fecb1_token",
            "OPENCODE_CONFIG_CONTENT": json.dumps({"provider": {"opencode-go": {"options": {"apiKey": "fecb1_token"}}}}),
        }
        assert not inspect_container_for_provider_credentials(environment=broker_env)

    def test_provider_key_in_files_is_found_by_secret_value_only(self) -> None:
        findings = inspect_container_for_provider_credentials(
            files={
                "/home/user/config.json": f'{{"key": "{_PROVIDER_SECRET}"}}',
                "/home/user/doc.md": "OPENAI_API_KEY=your-api-key-here",
                "/home/user/note.txt": f"token={_PROVIDER_SECRET}",
                "/home/user/clean.txt": "nothing sensitive",
            },
            secret_values=[_PROVIDER_SECRET],
        )

        sources = {(finding.surface, finding.source, finding.kind) for finding in findings}
        assert ("files", "/home/user/config.json", "secret_value") in sources
        assert ("files", "/home/user/note.txt", "secret_value") in sources
        assert all(finding.source != "/home/user/doc.md" for finding in findings)
        assert all(finding.source != "/home/user/clean.txt" for finding in findings)

    def test_provider_key_in_configuration_shapes_is_found(self) -> None:
        findings = inspect_container_for_provider_credentials(
            configuration={
                "Env": [f"ANTHROPIC_API_KEY={_PROVIDER_SECRET}", "SAFE=value"],
                "Labels": {"OPENAI_API_KEY": "seed"},
                "Nested": {"list": [{"note": f"value {_PROVIDER_SECRET}"}, 3, None, True]},
                "Scalar": f"api={_PROVIDER_SECRET}",
                "ScalarDocumentation": "GEMINI_API_KEY: your-key-here",
            },
            secret_values=[_PROVIDER_SECRET],
        )

        pairs = {(finding.source, finding.kind) for finding in findings}
        assert ("configuration.Env[0]", "secret_value") in pairs
        assert ("configuration.Labels.OPENAI_API_KEY", "env_name") in pairs
        assert ("configuration.Nested.list[0].note", "secret_value") in pairs
        assert ("configuration.Scalar", "secret_value") in pairs
        assert all(source != "configuration.ScalarDocumentation" for source, _kind in pairs)

    def test_assert_guard_fails_closed_with_named_code_and_surfaces(self) -> None:
        with pytest.raises(ProviderCredentialLeakError) as exc_info:
            assert_no_provider_credentials_in_container(
                environment={"OPENAI_API_KEY": "seed"},
                files={"/home/user/config": f"value {_PROVIDER_SECRET}"},
                secret_values=[_PROVIDER_SECRET],
            )

        error = exc_info.value
        assert error.error_code == ERROR_CODE_PROVIDER_CREDENTIAL_IN_CONTAINER
        assert len(error.findings) == 2
        surfaces = {finding.surface for finding in error.findings}
        assert surfaces == {"environment", "files"}
        assert "environment, files" in str(error)

    def test_negative_seed_detects_provider_key_in_files_and_configuration(self) -> None:
        with pytest.raises(ProviderCredentialLeakError, match="provider credential found"):
            assert_no_provider_credentials_in_container(
                files={"/home/user/config.yaml": f"key: {_PROVIDER_SECRET}"},
                secret_values=[_PROVIDER_SECRET],
            )
        with pytest.raises(ProviderCredentialLeakError, match="provider credential found"):
            assert_no_provider_credentials_in_container(configuration={"env": {"ANTHROPIC_API_KEY": "seed"}})

    def test_docker_snapshot_inspection_reads_env_labels_and_mounts(self) -> None:
        snapshot = {
            "Config": {
                "Image": "runner:latest",
                "Env": ["SAFE=value", "OPENAI_API_KEY=seed", "MALFORMED_ENTRY", 42],
                "Labels": {"OPENAI_API_KEY": "seed"},
                "Cmd": ["sleep", "infinity"],
                "Entrypoint": None,
                "WorkingDir": "/home/user",
                "User": "1001:1001",
            },
            "Mounts": [{"Source": "vol", "Destination": "/home/user"}],
        }

        findings = inspect_container_snapshot_for_provider_credentials(
            snapshot,
            files={"/home/user/config": f"prefix {_PROVIDER_SECRET}"},
            secret_values=[_PROVIDER_SECRET],
        )

        surfaces = {finding.surface for finding in findings}
        assert surfaces == {"environment", "files", "configuration"}
        assert any(finding.source == "OPENAI_API_KEY" for finding in findings)

    def test_docker_snapshot_without_config_mapping_uses_top_level_and_tolerates_bad_env(self) -> None:
        findings = inspect_container_snapshot_for_provider_credentials(
            {"Image": "runner:latest", "Env": "not-a-list"},
            secret_values=[_PROVIDER_SECRET],
        )
        assert not findings

        snapshot = {"Config": {"Env": [f"SAFE={_PROVIDER_SECRET}"]}}
        findings = inspect_container_snapshot_for_provider_credentials(snapshot, secret_values=[_PROVIDER_SECRET])
        assert any(finding.source == "SAFE" for finding in findings)

    def test_decode_context_files_handles_plain_base64_and_invalid_base64(self) -> None:
        encoded = base64.b64encode(b"OPENAI_API_KEY=seed").decode()
        decoded = decode_context_files_for_inspection(
            {
                "/home/user/plain.txt": "plain",
                "/home/user/config.b64": encoded,
                "/home/user/broken.b64": "not-valid-base64!!!",
            }
        )

        assert decoded["/home/user/plain.txt"] == "plain"
        assert decoded["/home/user/config"] == "OPENAI_API_KEY=seed"
        assert decoded["/home/user/broken"] == "not-valid-base64!!!"
        assert not decode_context_files_for_inspection(None)
        assert decode_context_files_for_inspection({"/home/user/int.txt": 5}) == {"/home/user/int.txt": "5"}

    def test_decoded_context_file_provider_key_fails_guard(self) -> None:
        encoded = base64.b64encode(f"key={_PROVIDER_SECRET}".encode()).decode()
        decoded = decode_context_files_for_inspection({"/home/user/config.b64": encoded})
        with pytest.raises(ProviderCredentialLeakError, match="files"):
            assert_no_provider_credentials_in_container(files=decoded, secret_values=[_PROVIDER_SECRET])


def test_broker_token_replay_is_denied_and_recorded_for_run_audience_and_expiry(caplog: pytest.LogCaptureFixture) -> None:
    broker = _broker()
    issued = broker.mint_token(run_id=_RUN_ID, audience=EGRESS_AUDIENCE_MODEL, org_id=_ORG_ID, ttl_seconds=30)
    cases = (
        ("wrong-run", _OTHER_RUN_ID, EGRESS_AUDIENCE_MODEL, _NOW, DENIAL_WRONG_RUN),
        ("wrong-audience", _RUN_ID, "general-egress", _NOW, DENIAL_WRONG_AUDIENCE),
        ("expired", _RUN_ID, EGRESS_AUDIENCE_MODEL, _NOW + timedelta(seconds=31), DENIAL_EXPIRED),
    )
    with (
        caplog.at_level(logging.WARNING, logger="farna.core.egress_broker"),
        patch.object(egress_broker, "record_broker_token_denied") as metric,
    ):
        for label, expected_run, expected_audience, now, expected_reason in cases:
            exc = _deny(broker, issued.token, run_id=expected_run, audience=expected_audience, now=now)
            assert exc.reason == expected_reason, label
            assert exc.error_code == ERROR_CODE_TOKEN_DENIED

    reasons = [denial.reason for denial in broker._denials]
    assert reasons == [DENIAL_WRONG_RUN, DENIAL_WRONG_AUDIENCE, DENIAL_EXPIRED]
    assert metric.call_count == 3
    assert caplog.text.count("egress_broker.token_denied") == 3
    assert issued.token not in caplog.text


# ---------------------------------------------------------------------------
# KEYS-04: revoked key state denies a new broker token before mint
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_assert_run_broker_token_mintable_denies_revoked_key_before_mint() -> None:
    with (
        patch(
            "farna.auth.api_key.async_run_token_mint_denial",
            new=AsyncMock(return_value="key_revoked"),
        ),
        pytest.raises(EgressTokenMintDeniedError) as exc_info,
    ):
        await assert_run_broker_token_mintable(
            session_factory=lambda: None,
            org_id=_ORG_ID,
            run_id=_RUN_ID,
        )
    assert exc_info.value.reason == "key_revoked"
    assert exc_info.value.error_code == ERROR_CODE_TOKEN_DENIED


@pytest.mark.asyncio
async def test_assert_run_broker_token_mintable_allows_when_key_state_is_live() -> None:
    with patch(
        "farna.auth.api_key.async_run_token_mint_denial",
        new=AsyncMock(return_value=None),
    ) as denial:
        await assert_run_broker_token_mintable(
            session_factory=lambda: None,
            org_id=_ORG_ID,
            run_id=_RUN_ID,
        )
    assert denial.await_count == 1


@pytest.mark.asyncio
async def test_assert_run_broker_token_mintable_without_session_context_is_noop() -> None:
    await assert_run_broker_token_mintable(session_factory=None, org_id=_ORG_ID, run_id=_RUN_ID)


# ---------------------------------------------------------------------------
# FAR-3369: sealed general-egress policy, node claims and signing-key probe
# ---------------------------------------------------------------------------


def _forged_token(broker: EgressTokenBroker, **overrides: Any) -> str:
    now = _NOW.timestamp()
    payload: dict[str, Any] = {
        "v": 1,
        "jti": "forged-jti",
        "rid": _RUN_ID,
        "aud": EGRESS_AUDIENCE_MODEL,
        "org": _ORG_ID,
        "hcr": False,
        "iat": now,
        "exp": now + 300,
    }
    payload.update(overrides)
    encrypted = broker._fernet().encrypt(json.dumps(payload, sort_keys=True).encode("utf-8"))
    return "fecb1_" + encrypted.decode("ascii")


def test_general_egress_token_round_trips_node_and_sealed_policy() -> None:
    broker = _broker()
    policy = SealedEgressPolicy(mode=SEALED_EGRESS_SELECTED, allowlist=("api.example.com:443", "github.com:443"))
    issued = broker.mint_token(
        run_id=_RUN_ID,
        audience=EGRESS_AUDIENCE_GENERAL,
        org_id=_ORG_ID,
        ttl_seconds=120,
        node_id="node-7",
        egress_policy=policy,
    )

    claims = broker.verify_token(issued.token, run_id=_RUN_ID, audience=EGRESS_AUDIENCE_GENERAL)

    assert claims.audience == EGRESS_AUDIENCE_GENERAL
    assert claims.node_id == "node-7"
    assert claims.egress_policy == policy


def test_outbound_sealed_policy_round_trips_without_allowlist() -> None:
    broker = _broker()
    policy = SealedEgressPolicy(mode=SEALED_EGRESS_OUTBOUND)
    issued = broker.mint_token(
        run_id=_RUN_ID,
        audience=EGRESS_AUDIENCE_GENERAL,
        org_id=_ORG_ID,
        ttl_seconds=120,
        egress_policy=policy,
    )

    claims = broker.verify_token(issued.token, run_id=_RUN_ID, audience=EGRESS_AUDIENCE_GENERAL)

    assert claims.egress_policy == policy
    assert claims.node_id is None


def test_token_without_policy_claims_has_none_policy() -> None:
    broker = _broker()
    issued = broker.mint_token(run_id=_RUN_ID, audience=EGRESS_AUDIENCE_MODEL, org_id=_ORG_ID, ttl_seconds=120)
    claims = broker.verify_token(issued.token, run_id=_RUN_ID, audience=EGRESS_AUDIENCE_MODEL)
    assert claims.egress_policy is None
    assert claims.node_id is None


@pytest.mark.parametrize(
    "overrides",
    [
        {"nid": 123},
        {"nid": ["node"]},
        {"egr": "not-a-mapping"},
        {"egr": {"m": "bogus", "a": []}},
        {"egr": {"m": "selected", "a": []}},
        {"egr": {"m": "outbound", "a": ["api.example.com:443"]}},
        {"egr": {"m": "selected", "a": [123]}},
        {"egr": {"m": "selected"}},
    ],
    ids=[
        "node-id-int",
        "node-id-list",
        "policy-not-mapping",
        "unknown-mode",
        "selected-empty",
        "outbound-allowlist",
        "allowlist-non-string",
        "allowlist-missing",
    ],
)
def test_malformed_optional_claims_are_denied_as_invalid(overrides: dict[str, Any]) -> None:
    broker = _broker()
    token = _forged_token(broker, **overrides)
    exc = _deny(broker, token, run_id=_RUN_ID, audience=EGRESS_AUDIENCE_MODEL)
    assert exc.reason == DENIAL_INVALID_TOKEN
    assert exc.error_code == ERROR_CODE_TOKEN_DENIED


def test_valid_forged_policy_claims_are_parsed() -> None:
    broker = _broker()
    token = _forged_token(broker, egr={"m": "selected", "a": ["api.example.com:443"]}, nid="node-9")
    claims = broker.verify_token(token, run_id=_RUN_ID, audience=EGRESS_AUDIENCE_MODEL)
    assert claims.node_id == "node-9"
    assert claims.egress_policy == SealedEgressPolicy(mode=SEALED_EGRESS_SELECTED, allowlist=("api.example.com:443",))


def test_sealed_egress_policy_refuses_invalid_combinations() -> None:
    with pytest.raises(ValueError, match="unrecognised sealed egress mode"):
        SealedEgressPolicy(mode="bogus")
    with pytest.raises(ValueError, match="needs at least one approved destination"):
        SealedEgressPolicy(mode=SEALED_EGRESS_SELECTED)
    with pytest.raises(ValueError, match="cannot carry an allowlist"):
        SealedEgressPolicy(mode=SEALED_EGRESS_OUTBOUND, allowlist=("api.example.com:443",))


def test_assert_signing_key_available_reports_missing_key() -> None:
    _broker().assert_signing_key_available()
    with pytest.raises(EgressBrokerUnavailableError) as exc_info:
        _broker(signing_key="").assert_signing_key_available()
    assert exc_info.value.error_code == ERROR_CODE_BROKER_UNAVAILABLE


def test_derive_egress_token_key_refuses_unknown_purpose() -> None:
    with pytest.raises(ValueError, match="unknown egress token key purpose"):
        egress_broker.derive_egress_token_key("master-key", purpose="unexpected")


def test_general_key_env_broker_verifies_general_and_cannot_decrypt_model(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        egress_broker.EGRESS_TOKEN_KEY_ENV,
        egress_broker.derive_egress_token_key("master-key", purpose=egress_broker.EGRESS_TOKEN_KEY_PURPOSE_GENERAL),
    )
    monkeypatch.delenv(egress_broker.EGRESS_TOKEN_KEY_OLD_ENV, raising=False)
    env_broker = EgressTokenBroker(clock=lambda: _NOW)
    issued = env_broker.mint_token(
        run_id=_RUN_ID,
        audience=EGRESS_AUDIENCE_GENERAL,
        egress_policy=SealedEgressPolicy(mode=SEALED_EGRESS_OUTBOUND),
    )
    with pytest.raises(EgressBrokerUnavailableError):
        env_broker.mint_token(run_id=_RUN_ID, audience=EGRESS_AUDIENCE_MODEL)
    monkeypatch.delenv(egress_broker.EGRESS_TOKEN_KEY_ENV, raising=False)
    with (
        patch.dict(os.environ, {"FERNET_KEY": "master-key"}, clear=False),
        patch("farna.settings.get_settings", return_value=SimpleNamespace(fernet_key="master-key", fernet_key_old="")),
    ):
        master_broker = EgressTokenBroker(clock=lambda: _NOW)
        claims = master_broker.verify_token(issued.token, run_id=_RUN_ID, audience=EGRESS_AUDIENCE_GENERAL, now=_NOW)
        model_token = master_broker.mint_token(
            run_id=_RUN_ID,
            audience=EGRESS_AUDIENCE_MODEL,
            host_credentials={"OPENCODE_API_KEY": _PROVIDER_SECRET},
        )
    assert claims.run_id == _RUN_ID
    exc = _deny(env_broker, model_token.token, run_id=_RUN_ID, audience=EGRESS_AUDIENCE_GENERAL)
    assert exc.reason == DENIAL_INVALID_TOKEN


def test_general_audience_refuses_host_credentials() -> None:
    broker = _broker()
    with pytest.raises(ValueError, match="general egress tokens cannot carry host credentials"):
        broker.mint_token(
            run_id=_RUN_ID,
            audience=EGRESS_AUDIENCE_GENERAL,
            host_credentials={"OPENCODE_API_KEY": _PROVIDER_SECRET},
        )


def test_build_container_egress_env_binds_node_id_claim() -> None:
    broker = _broker()
    env = build_container_egress_env(
        run_id=_RUN_ID,
        org_id=_ORG_ID,
        ttl_seconds=300,
        broker=broker,
        now=_NOW,
        node_id="node-5",
    )
    claims = broker.verify_token(
        env[EGRESS_BROKER_TOKEN_ENV],
        run_id=_RUN_ID,
        audience=env[EGRESS_BROKER_AUDIENCE_ENV],
        now=_NOW,
    )
    assert claims.node_id == "node-5"
    env_without_node = build_container_egress_env(
        run_id=_RUN_ID,
        org_id=_ORG_ID,
        ttl_seconds=300,
        broker=broker,
        now=_NOW,
    )
    claims_without_node = broker.verify_token(
        env_without_node[EGRESS_BROKER_TOKEN_ENV],
        run_id=_RUN_ID,
        audience=EGRESS_AUDIENCE_MODEL,
        now=_NOW,
    )
    assert claims_without_node.node_id is None
