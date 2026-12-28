"""Tests for the production egress broker consumer proxy (FAR-3365)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from farna.api.main import app
from farna.api.routes import egress_broker as egress_route
from farna.core.egress_broker import (
    DENIAL_EXPIRED,
    DENIAL_INVALID_TOKEN,
    DENIAL_WRONG_AUDIENCE,
    DENIAL_WRONG_RUN,
    EGRESS_AUDIENCE_MODEL,
    EgressBrokerError,
    EgressBrokerUnavailableError,
    EgressTokenBroker,
    EgressTokenClaims,
    reset_default_egress_broker,
)

_RUN_ID = "22222222-2222-2222-2222-222222222222"
_OTHER_RUN_ID = "33333333-3333-3333-3333-333333333333"
_ORG_ID = "11111111-1111-1111-1111-111111111111"
_NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
_PROVIDER_SECRET = "sk-live-provider-secret"
_BROKER_URL = f"/api/v1/egress/broker/{_RUN_ID}/proxy/OPENCODE_API_KEY/v1/chat/completions"


def _broker_url(credential_env: str) -> str:
    return f"/api/v1/egress/broker/{_RUN_ID}/proxy/{credential_env}/v1/chat/completions"


@pytest.fixture(autouse=True)
def _isolated_broker() -> Any:
    reset_default_egress_broker()
    yield
    reset_default_egress_broker()


class _FakeResponse:
    def __init__(self, *, status_code: int = 200, body: bytes = b'{"id":"chatcmpl-1"}', content_type: str = "application/json") -> None:
        self.status_code = status_code
        self.headers = {"content-type": content_type}
        self._body = body
        self.closed = False

    async def aiter_raw(self) -> Any:
        yield self._body

    async def aclose(self) -> None:
        self.closed = True


class _FakeClient:
    def __init__(self, response: _FakeResponse | None = None, error: Exception | None = None) -> None:
        self._response = response or _FakeResponse()
        self._error = error
        self.requests: list[dict[str, Any]] = []
        self.closed = False

    def build_request(self, method: str, url: str, *, content: bytes, headers: dict[str, str]) -> SimpleNamespace:
        self.requests.append({"method": method, "url": url, "content": content, "headers": dict(headers)})
        return SimpleNamespace(method=method, url=url)

    async def send(self, request: Any, *, stream: bool) -> _FakeResponse:
        assert stream is True
        if self._error is not None:
            raise self._error
        return self._response

    async def aclose(self) -> None:
        self.closed = True


def _clone_broker() -> EgressTokenBroker:
    return EgressTokenBroker(signing_key="unit-test-signing-key", clock=lambda: _NOW)


def _use_broker(monkeypatch: pytest.MonkeyPatch, broker: EgressTokenBroker) -> None:
    monkeypatch.setattr(egress_route, "default_egress_broker", lambda: broker)


def test_minted_token_is_redeemed_and_host_credential_injected(monkeypatch: pytest.MonkeyPatch) -> None:
    broker = _clone_broker()
    _use_broker(monkeypatch, broker)
    issued = broker.mint_token(
        run_id=_RUN_ID,
        audience=EGRESS_AUDIENCE_MODEL,
        org_id=_ORG_ID,
        host_credentials={"OPENCODE_API_KEY": _PROVIDER_SECRET},
        now=_NOW,
    )
    fake_client = _FakeClient()
    pinned = AsyncMock(return_value=fake_client)
    monkeypatch.setattr(egress_route, "pinned_async_client", pinned)

    response = TestClient(app).post(
        _BROKER_URL,
        headers={"Authorization": f"Bearer {issued.token}", "X-Custom": "kept"},
        content=b'{"model":"opencode-go/demo","messages":[]}',
    )

    assert response.status_code == 200
    assert response.json() == {"id": "chatcmpl-1"}
    assert len(fake_client.requests) == 1
    forwarded = fake_client.requests[0]
    assert forwarded["method"] == "POST"
    assert forwarded["url"] == "https://opencode.ai/zen/go/v1/chat/completions"
    assert forwarded["content"] == b'{"model":"opencode-go/demo","messages":[]}'
    assert forwarded["headers"]["Authorization"] == f"Bearer {_PROVIDER_SECRET}"
    assert forwarded["headers"]["x-custom"] == "kept"
    assert forwarded["headers"]["accept-encoding"] == "identity"
    assert issued.token not in str(forwarded["headers"])
    assert issued.token not in str(fake_client.requests)
    assert _PROVIDER_SECRET not in response.text
    assert fake_client.closed is True
    assert pinned.await_args.kwargs["timeout"] == egress_route._UPSTREAM_TIMEOUT_SECONDS


def test_query_string_is_forwarded_to_upstream(monkeypatch: pytest.MonkeyPatch) -> None:
    broker = _clone_broker()
    _use_broker(monkeypatch, broker)
    issued = broker.mint_token(
        run_id=_RUN_ID,
        audience=EGRESS_AUDIENCE_MODEL,
        org_id=_ORG_ID,
        host_credentials={"OPENAI_API_KEY": "sk-openai"},
        now=_NOW,
    )
    fake_client = _FakeClient()
    monkeypatch.setattr(egress_route, "pinned_async_client", AsyncMock(return_value=fake_client))

    response = TestClient(app).post(
        f"{_broker_url('OPENAI_API_KEY')}?alt=sse&api-version=2024-01-01",
        headers={"Authorization": f"Bearer {issued.token}"},
    )

    assert response.status_code == 200
    assert fake_client.requests[0]["url"] == "https://api.openai.com/v1/chat/completions?alt=sse&api-version=2024-01-01"


def test_response_content_encoding_header_is_forwarded(monkeypatch: pytest.MonkeyPatch) -> None:
    broker = _clone_broker()
    _use_broker(monkeypatch, broker)
    issued = broker.mint_token(
        run_id=_RUN_ID,
        audience=EGRESS_AUDIENCE_MODEL,
        org_id=_ORG_ID,
        host_credentials={"OPENCODE_API_KEY": _PROVIDER_SECRET},
        now=_NOW,
    )
    fake_response = _FakeResponse()
    fake_response.headers["content-encoding"] = "identity"
    fake_client = _FakeClient(response=fake_response)
    monkeypatch.setattr(egress_route, "pinned_async_client", AsyncMock(return_value=fake_client))

    response = TestClient(app).post(_BROKER_URL, headers={"Authorization": f"Bearer {issued.token}"})

    assert response.status_code == 200
    assert response.headers["content-encoding"] == "identity"


@pytest.mark.parametrize(
    ("token_run_id", "token_audience", "ttl", "now_offset", "expected_status", "expected_reason"),
    [
        (_OTHER_RUN_ID, EGRESS_AUDIENCE_MODEL, 300, 0, 403, DENIAL_WRONG_RUN),
        (_RUN_ID, "general-egress", 300, 0, 403, DENIAL_WRONG_AUDIENCE),
        (_RUN_ID, EGRESS_AUDIENCE_MODEL, 10, 11, 401, DENIAL_EXPIRED),
    ],
)
def test_replayed_wrong_audience_and_expired_tokens_are_denied_and_recorded(
    monkeypatch: pytest.MonkeyPatch,
    token_run_id: str,
    token_audience: str,
    ttl: int,
    now_offset: int,
    expected_status: int,
    expected_reason: str,
) -> None:
    clock = [_NOW]
    broker = EgressTokenBroker(signing_key="unit-test-signing-key", clock=lambda: clock[0])
    _use_broker(monkeypatch, broker)
    issued = broker.mint_token(
        run_id=token_run_id,
        audience=token_audience,
        org_id=_ORG_ID,
        ttl_seconds=ttl,
        host_credentials={"OPENCODE_API_KEY": _PROVIDER_SECRET},
        now=_NOW,
    )
    clock[0] = _NOW + timedelta(seconds=now_offset)
    fake_client = _FakeClient()
    monkeypatch.setattr(egress_route, "pinned_async_client", AsyncMock(return_value=fake_client))

    response = TestClient(app).post(_BROKER_URL, headers={"Authorization": f"Bearer {issued.token}"})

    assert response.status_code == expected_status
    assert expected_reason in response.json()["detail"]
    assert [denial.reason for denial in broker._denials] == [expected_reason]
    assert not fake_client.requests
    assert issued.token not in response.text


@pytest.mark.parametrize("authorization", [None, "Basic dXNlcjpwYXNz", "Bearer "])
def test_missing_or_non_bearer_token_is_denied_as_invalid_and_recorded(
    monkeypatch: pytest.MonkeyPatch,
    authorization: str | None,
) -> None:
    broker = _clone_broker()
    _use_broker(monkeypatch, broker)
    headers = {"Authorization": authorization} if authorization is not None else {}

    response = TestClient(app).post(_BROKER_URL, headers=headers)

    assert response.status_code == 401
    assert DENIAL_INVALID_TOKEN in response.json()["detail"]
    assert [denial.reason for denial in broker._denials] == [DENIAL_INVALID_TOKEN]


def test_token_without_a_bound_credential_for_selector_returns_503(monkeypatch: pytest.MonkeyPatch) -> None:
    broker = _clone_broker()
    _use_broker(monkeypatch, broker)
    issued = broker.mint_token(
        run_id=_RUN_ID,
        audience=EGRESS_AUDIENCE_MODEL,
        org_id=_ORG_ID,
        now=_NOW,
        host_credentials={"OPENAI_API_KEY": "sk-openai"},
    )

    response = TestClient(app).post(_BROKER_URL, headers={"Authorization": f"Bearer {issued.token}"})

    assert response.status_code == 503
    assert "requested provider credential is not bound" in response.json()["detail"]


def test_token_without_any_bound_credentials_returns_503(monkeypatch: pytest.MonkeyPatch) -> None:
    broker = _clone_broker()
    _use_broker(monkeypatch, broker)
    issued = broker.mint_token(
        run_id=_RUN_ID,
        audience=EGRESS_AUDIENCE_MODEL,
        org_id=_ORG_ID,
        now=_NOW,
    )

    response = TestClient(app).post(_BROKER_URL, headers={"Authorization": f"Bearer {issued.token}"})

    assert response.status_code == 503
    assert "requested provider credential is not bound" in response.json()["detail"]


def test_credentials_are_resolved_from_the_single_verification_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    broker = _clone_broker()
    issued = broker.mint_token(
        run_id=_RUN_ID,
        audience=EGRESS_AUDIENCE_MODEL,
        org_id=_ORG_ID,
        host_credentials={"OPENCODE_API_KEY": _PROVIDER_SECRET},
        now=_NOW,
    )

    def _fail_resolve(*_args: Any, **_kwargs: Any) -> dict[str, str]:
        raise AssertionError("resolve_host_credentials must not be called on the route hot path")

    monkeypatch.setattr(broker, "resolve_host_credentials", _fail_resolve)
    _use_broker(monkeypatch, broker)
    fake_client = _FakeClient()
    monkeypatch.setattr(egress_route, "pinned_async_client", AsyncMock(return_value=fake_client))

    response = TestClient(app).post(_BROKER_URL, headers={"Authorization": f"Bearer {issued.token}"})

    assert response.status_code == 200
    assert fake_client.requests[0]["headers"]["Authorization"] == f"Bearer {_PROVIDER_SECRET}"


def test_unsupported_credential_selector_returns_400(monkeypatch: pytest.MonkeyPatch) -> None:
    broker = _clone_broker()
    _use_broker(monkeypatch, broker)
    issued = broker.mint_token(
        run_id=_RUN_ID,
        audience=EGRESS_AUDIENCE_MODEL,
        org_id=_ORG_ID,
        now=_NOW,
        host_credentials={"OPENCODE_API_KEY": _PROVIDER_SECRET},
    )

    response = TestClient(app).post(_broker_url("COHERE_API_KEY"), headers={"Authorization": f"Bearer {issued.token}"})

    assert response.status_code == 400
    assert "unsupported_credential_selector" in response.json()["detail"]


def test_multi_credential_token_routes_each_selector_to_its_own_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    broker = _clone_broker()
    _use_broker(monkeypatch, broker)
    issued = broker.mint_token(
        run_id=_RUN_ID,
        audience=EGRESS_AUDIENCE_MODEL,
        org_id=_ORG_ID,
        now=_NOW,
        host_credentials={"OPENCODE_API_KEY": "sk-opencode", "ANTHROPIC_API_KEY": "sk-anthropic"},
    )
    fake_client = _FakeClient()
    monkeypatch.setattr(egress_route, "pinned_async_client", AsyncMock(return_value=fake_client))
    client = TestClient(app)

    opener = client.post(_broker_url("OPENCODE_API_KEY"), headers={"Authorization": f"Bearer {issued.token}"})
    anthropic = client.post(_broker_url("ANTHROPIC_API_KEY"), headers={"x-api-key": issued.token})

    assert opener.status_code == 200
    assert anthropic.status_code == 200
    assert fake_client.requests[0]["url"] == "https://opencode.ai/zen/go/v1/chat/completions"
    assert fake_client.requests[0]["headers"]["Authorization"] == "Bearer sk-opencode"
    assert fake_client.requests[1]["url"] == "https://api.anthropic.com/v1/chat/completions"
    assert fake_client.requests[1]["headers"]["x-api-key"] == "sk-anthropic"
    assert "Authorization" not in fake_client.requests[1]["headers"]


def test_broker_signing_key_failure_returns_503(monkeypatch: pytest.MonkeyPatch) -> None:
    class _UnavailableBroker:
        def verify_token(self, *args: Any, **kwargs: Any) -> EgressTokenClaims:
            raise EgressBrokerUnavailableError("egress broker signing key is not configured")

    _use_broker(monkeypatch, _UnavailableBroker())  # type: ignore[arg-type]

    response = TestClient(app).post(_BROKER_URL, headers={"Authorization": "Bearer fecb1_token"})

    assert response.status_code == 503
    assert "egress.broker_unavailable" in response.json()["detail"]


def test_generic_broker_error_returns_503(monkeypatch: pytest.MonkeyPatch) -> None:
    class _BrokenBroker:
        def verify_token(self, *args: Any, **kwargs: Any) -> EgressTokenClaims:
            raise EgressBrokerError("broker failed", error_code="egress.broker_error")

    _use_broker(monkeypatch, _BrokenBroker())  # type: ignore[arg-type]

    response = TestClient(app).post(_BROKER_URL, headers={"Authorization": "Bearer fecb1_token"})

    assert response.status_code == 503
    assert "egress.broker_error" in response.json()["detail"]


def test_http_exception_from_upstream_send_is_re_raised(monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi import HTTPException

    broker = _clone_broker()
    _use_broker(monkeypatch, broker)
    issued = broker.mint_token(
        run_id=_RUN_ID,
        audience=EGRESS_AUDIENCE_MODEL,
        org_id=_ORG_ID,
        host_credentials={"OPENCODE_API_KEY": _PROVIDER_SECRET},
        now=_NOW,
    )
    monkeypatch.setattr(
        egress_route,
        "_send_upstream_request",
        AsyncMock(side_effect=HTTPException(status_code=400, detail="bad upstream request")),
    )

    response = TestClient(app).post(_BROKER_URL, headers={"Authorization": f"Bearer {issued.token}"})

    assert response.status_code == 400


def test_upstream_failure_returns_502_and_closes_client(monkeypatch: pytest.MonkeyPatch) -> None:
    broker = _clone_broker()
    _use_broker(monkeypatch, broker)
    issued = broker.mint_token(
        run_id=_RUN_ID,
        audience=EGRESS_AUDIENCE_MODEL,
        org_id=_ORG_ID,
        host_credentials={"OPENCODE_API_KEY": _PROVIDER_SECRET},
        now=_NOW,
    )
    fake_client = _FakeClient(error=RuntimeError("upstream unreachable"))
    monkeypatch.setattr(egress_route, "pinned_async_client", AsyncMock(return_value=fake_client))

    response = TestClient(app).post(_BROKER_URL, headers={"Authorization": f"Bearer {issued.token}"})

    assert response.status_code == 502
    assert "egress.broker_upstream_unavailable" in response.json()["detail"]
    assert fake_client.closed is True


def test_anthropic_client_sends_broker_token_in_x_api_key_and_gets_provider_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Real Anthropic client shape: broker token in x-api-key, no Authorization header."""
    broker = _clone_broker()
    _use_broker(monkeypatch, broker)
    issued = broker.mint_token(
        run_id=_RUN_ID,
        audience=EGRESS_AUDIENCE_MODEL,
        org_id=_ORG_ID,
        host_credentials={"ANTHROPIC_API_KEY": "sk-ant-secret"},
        now=_NOW,
    )
    fake_client = _FakeClient()
    monkeypatch.setattr(egress_route, "pinned_async_client", AsyncMock(return_value=fake_client))

    response = TestClient(app).post(
        f"/api/v1/egress/broker/{_RUN_ID}/proxy/ANTHROPIC_API_KEY/v1/messages",
        headers={"x-api-key": issued.token, "anthropic-version": "2023-06-01"},
        content=b'{"model":"claude","messages":[]}',
    )

    assert response.status_code == 200
    request = fake_client.requests[0]
    assert request["url"] == "https://api.anthropic.com/v1/messages"
    assert request["headers"]["x-api-key"] == "sk-ant-secret"
    assert request["headers"]["anthropic-version"] == "2023-06-01"
    assert "Authorization" not in request["headers"]
    assert issued.token not in str(request["headers"])


@pytest.mark.parametrize("x_api_key", ["", "   ", "not-a-broker-token", "fecb1_forged"])
def test_invalid_x_api_key_token_is_denied_as_invalid_and_recorded(
    monkeypatch: pytest.MonkeyPatch,
    x_api_key: str,
) -> None:
    broker = _clone_broker()
    _use_broker(monkeypatch, broker)

    response = TestClient(app).post(_broker_url("ANTHROPIC_API_KEY"), headers={"x-api-key": x_api_key})

    assert response.status_code == 401
    assert DENIAL_INVALID_TOKEN in response.json()["detail"]
    assert [denial.reason for denial in broker._denials] == [DENIAL_INVALID_TOKEN]


@pytest.mark.parametrize("path", ["v1/../secret", "v1//chat", "", "v1/chat?x=1", "v1/chat x"])
def test_invalid_upstream_path_is_rejected(path: str) -> None:
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc_info:
        egress_route._validated_upstream_path(path)
    assert exc_info.value.status_code == 400


def test_upstream_url_strips_duplicate_v1_prefix() -> None:
    assert egress_route._upstream_url_for("OPENAI_API_KEY", "v1/chat/completions") == "https://api.openai.com/v1/chat/completions"
    assert egress_route._upstream_url_for("OPENAI_API_KEY", "v1") == "https://api.openai.com/v1"
    assert egress_route._upstream_url_for("OPENAI_API_KEY", "chat/completions") == "https://api.openai.com/v1/chat/completions"
    assert egress_route._upstream_url_for("OPENCODE_API_KEY", "v1/chat/completions") == "https://opencode.ai/zen/go/v1/chat/completions"
    assert egress_route._upstream_url_for("OPENAI_API_KEY", "v1/models:generate") == "https://api.openai.com/v1/models:generate"
    with pytest.raises(KeyError):
        egress_route._upstream_url_for("COHERE_API_KEY", "v1/chat/completions")
    with pytest.raises(KeyError):
        egress_route._upstream_url_for("GEMINI_API_KEY", "v1/chat/completions")
    from fastapi import HTTPException

    with pytest.raises(HTTPException, match="invalid_upstream_path"):
        egress_route._upstream_url_for("OPENAI_API_KEY", "v1/chat/completions", query="a=1\r\nX: y")


def test_second_broker_process_can_redeem_a_token_minted_elsewhere(monkeypatch: pytest.MonkeyPatch) -> None:
    """Token state is carried in the encrypted token, so a fresh process resolves it."""
    issuing_broker = EgressTokenBroker(signing_key="shared-signing-key")
    issued = issuing_broker.mint_token(
        run_id=_RUN_ID,
        audience=EGRESS_AUDIENCE_MODEL,
        org_id=_ORG_ID,
        host_credentials={"OPENCODE_API_KEY": _PROVIDER_SECRET},
    )
    redeeming_broker = EgressTokenBroker(signing_key="shared-signing-key")
    _use_broker(monkeypatch, redeeming_broker)
    fake_client = _FakeClient()
    monkeypatch.setattr(egress_route, "pinned_async_client", AsyncMock(return_value=fake_client))

    response = TestClient(app).post(_BROKER_URL, headers={"Authorization": f"Bearer {issued.token}"})

    assert response.status_code == 200
    assert fake_client.requests[0]["headers"]["Authorization"] == f"Bearer {_PROVIDER_SECRET}"
