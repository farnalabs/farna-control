import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pytest_bdd import given, parsers, scenarios, then, when

from farna.api.main import app
from farna.api.routes import egress_broker as egress_route
from farna.core.egress_broker import (
    DENIAL_EXPIRED,
    DENIAL_INVALID_TOKEN,
    DENIAL_WRONG_AUDIENCE,
    DENIAL_WRONG_RUN,
    EGRESS_AUDIENCE_MODEL,
    EGRESS_BROKER_AUDIENCE_ENV,
    EGRESS_BROKER_TOKEN_ENV,
    SURFACE_CONFIGURATION,
    SURFACE_ENVIRONMENT,
    SURFACE_FILES,
    EgressTokenBroker,
    EgressTokenDeniedError,
    ProviderCredentialLeakError,
    build_container_egress_env,
    build_opencode_egress_config,
    inspect_container_for_provider_credentials,
    reset_default_egress_broker,
)

scenarios("../features/security/egress_broker.feature")

_ORG_ID = "org-bdd"
_PROVIDER_SECRET = "sk-live-provider-secret"


@pytest.fixture
def ctx() -> dict[str, Any]:
    return {}


class _FakeResponse:
    def __init__(self) -> None:
        self.status_code = 200
        self.headers = {"content-type": "application/json"}
        self.closed = False

    async def aiter_raw(self) -> Any:
        yield b'{"id":"chatcmpl-bdd"}'

    async def aclose(self) -> None:
        self.closed = True


class _FakeClient:
    def __init__(self) -> None:
        self.response = _FakeResponse()
        self.requests: list[dict[str, Any]] = []
        self.closed = False

    def build_request(self, method: str, url: str, *, content: bytes, headers: dict[str, str]) -> SimpleNamespace:
        self.requests.append({"method": method, "url": url, "content": content, "headers": dict(headers)})
        return SimpleNamespace(method=method, url=url)

    async def send(self, request: Any, *, stream: bool) -> _FakeResponse:
        assert stream is True
        return self.response

    async def aclose(self) -> None:
        self.closed = True


@given(parsers.parse('a fresh egress broker with signing key "{key}" at time "{iso}"'))
def step_fresh_broker(ctx: dict[str, Any], key: str, iso: str) -> None:
    ctx["now"] = datetime.fromisoformat(iso).astimezone(UTC)
    ctx["denials"] = []
    ctx["broker"] = EgressTokenBroker(
        signing_key=key,
        clock=lambda: ctx["now"],
        denial_sink=ctx["denials"].append,
    )


@given(parsers.parse('a broker token minted for run "{run_id}" with audience "{audience}" and TTL {ttl:d} seconds'))
def step_mint_token(ctx: dict[str, Any], run_id: str, audience: str, ttl: int) -> None:
    issued = ctx["broker"].mint_token(
        run_id=run_id,
        audience=audience,
        org_id=_ORG_ID,
        ttl_seconds=ttl,
        now=ctx["now"],
        host_credentials={"OPENCODE_API_KEY": _PROVIDER_SECRET},
    )
    ctx["issued"] = issued
    ctx["token"] = issued.token


@given(parsers.parse("the broker clock advances by {seconds:d} seconds"))
def step_advance_clock(ctx: dict[str, Any], seconds: int) -> None:
    ctx["now"] = ctx["now"] + timedelta(seconds=seconds)


@given("the token is tampered with")
def step_tamper_token(ctx: dict[str, Any]) -> None:
    token = ctx["token"]
    replacement = "A" if token[10] != "A" else "B"
    ctx["token"] = token[:10] + replacement + token[11:]


@when(parsers.parse('I verify the token for run "{run_id}" with audience "{audience}"'))
def step_verify_token(ctx: dict[str, Any], run_id: str, audience: str) -> None:
    try:
        ctx["claims"] = ctx["broker"].verify_token(ctx["token"], run_id=run_id, audience=audience)
    except EgressTokenDeniedError as exc:
        ctx["claims"] = None
        ctx["denial"] = exc.reason
    else:
        ctx["denial"] = None


@then(parsers.parse('the verification succeeds for run "{run_id}" and org "{org_id}"'))
def step_verify_success(ctx: dict[str, Any], run_id: str, org_id: str) -> None:
    assert ctx["denial"] is None
    claims = ctx["claims"]
    assert claims is not None
    assert claims.run_id == run_id
    assert claims.org_id == org_id
    assert claims.audience == EGRESS_AUDIENCE_MODEL


@then("the raw token is opaque and does not contain the provider credential")
def step_token_opaque(ctx: dict[str, Any]) -> None:
    token = ctx["token"]
    assert token.startswith("fecb1_")
    assert _PROVIDER_SECRET not in token


@then(parsers.parse('the token is denied with reason "{reason}"'))
def step_token_denied(ctx: dict[str, Any], reason: str) -> None:
    expected = {
        DENIAL_WRONG_RUN: "wrong_run",
        DENIAL_WRONG_AUDIENCE: "wrong_audience",
        DENIAL_EXPIRED: "expired",
        DENIAL_INVALID_TOKEN: "invalid_token",
    }
    assert ctx["denial"] == reason
    assert expected[ctx["denial"]] == reason


@then(parsers.parse('the denial ledger records "{reason}"'))
def step_denial_ledger(ctx: dict[str, Any], reason: str) -> None:
    denials = ctx["denials"]
    assert [denial.reason for denial in denials] == [reason]
    assert denials[0].token_hash
    assert ctx["token"] not in denials[0].token_hash


@when(parsers.parse('I resolve host credentials for run "{run_id}" with audience "{audience}"'))
def step_resolve_host_credentials(ctx: dict[str, Any], run_id: str, audience: str) -> None:
    ctx["resolved_host_credentials"] = ctx["broker"].resolve_host_credentials(
        ctx["token"],
        run_id=run_id,
        audience=audience,
    )


@then(parsers.parse('the resolved host credentials map "{name}" to "{value}"'))
def step_resolved_host_credentials(ctx: dict[str, Any], name: str, value: str) -> None:
    assert ctx["resolved_host_credentials"] == {name: value}


@when(parsers.parse('I build the container egress environment for run "{run_id}" with provider credential "{name}" value "{value}"'))
def step_build_container_env(ctx: dict[str, Any], run_id: str, name: str, value: str) -> None:
    ctx["env_run_id"] = run_id
    ctx["container_env"] = build_container_egress_env(
        run_id=run_id,
        org_id=_ORG_ID,
        provider_credentials={name: value},
        broker=ctx["broker"],
        now=ctx["now"],
    )


@then("the container environment exposes only the broker token and audience")
def step_container_env_keys(ctx: dict[str, Any]) -> None:
    assert set(ctx["container_env"]) == {EGRESS_BROKER_TOKEN_ENV, EGRESS_BROKER_AUDIENCE_ENV}
    assert ctx["container_env"][EGRESS_BROKER_AUDIENCE_ENV] == EGRESS_AUDIENCE_MODEL


@then(parsers.parse('the container environment does not contain "{secret}"'))
def step_container_env_no_secret(ctx: dict[str, Any], secret: str) -> None:
    assert all(secret not in value for value in ctx["container_env"].values())


@then(parsers.parse('the container token resolves "{name}" to "{value}"'))
def step_container_token_resolves(ctx: dict[str, Any], name: str, value: str) -> None:
    credentials = ctx["broker"].resolve_host_credentials(
        ctx["container_env"][EGRESS_BROKER_TOKEN_ENV],
        run_id=ctx["env_run_id"],
        audience=EGRESS_AUDIENCE_MODEL,
    )
    assert credentials == {name: value}


@when(parsers.parse('I inspect a container environment with "{name}" set to "{value}" and secret values "{secret}"'))
def step_inspect_container_env(ctx: dict[str, Any], name: str, value: str, secret: str) -> None:
    ctx["findings"] = inspect_container_for_provider_credentials(
        environment={name: value},
        secret_values=[secret],
    )


@when(parsers.parse('I inspect a container file "{path}" containing "{content}" with secret values "{secret}"'))
def step_inspect_container_file(ctx: dict[str, Any], path: str, content: str, secret: str) -> None:
    ctx["findings"] = inspect_container_for_provider_credentials(
        files={path: content},
        secret_values=[secret],
    )


@then(parsers.parse('the container guard reports "{kind}" on "{source}"'))
def step_container_guard_finding(ctx: dict[str, Any], kind: str, source: str) -> None:
    assert any(finding.kind == kind and finding.source == source for finding in ctx["findings"])


@then(parsers.parse('the container guard finding is on surface "{surface}"'))
def step_container_guard_surface(ctx: dict[str, Any], surface: str) -> None:
    expected = {
        "environment": SURFACE_ENVIRONMENT,
        "files": SURFACE_FILES,
        "configuration": SURFACE_CONFIGURATION,
    }
    assert ctx["findings"]
    assert all(finding.surface == expected[surface] for finding in ctx["findings"])


@given(parsers.parse('an existing OpenCode configuration routes model "{model}"'))
def step_existing_opencode_config(ctx: dict[str, Any], model: str) -> None:
    ctx["existing_opencode"] = json.dumps({"model": model, "provider": {"other": {"npm": "pkg"}}})


@given(parsers.parse('an existing OpenCode configuration sets provider "{provider_id}" apiKey to "{api_key}"'))
def step_existing_opencode_foreign_key(ctx: dict[str, Any], provider_id: str, api_key: str) -> None:
    ctx["existing_opencode"] = json.dumps({"provider": {provider_id: {"options": {"apiKey": api_key}}}})


@when(parsers.parse('I build the OpenCode egress config for credential "{credential_env}" with token "{token}" and proxy base "{base}"'))
def step_build_opencode_config(ctx: dict[str, Any], credential_env: str, token: str, base: str) -> None:
    ctx["opencode_config"] = json.loads(
        build_opencode_egress_config(
            broker_proxy_base_url=base,
            token=token,
            existing_content=ctx.get("existing_opencode"),
            credential_env_names=[credential_env],
        )
    )


@then(parsers.parse('the OpenCode config preserves model "{model}" and provider "other"'))
def step_opencode_config_preserved(ctx: dict[str, Any], model: str) -> None:
    parsed = ctx["opencode_config"]
    assert parsed["model"] == model
    assert parsed["provider"]["other"] == {"npm": "pkg"}


@then(parsers.parse('the OpenCode provider "{provider_id}" routes to "{base_url}" with apiKey "{token}"'))
def step_opencode_provider_route(ctx: dict[str, Any], provider_id: str, base_url: str, token: str) -> None:
    options = ctx["opencode_config"]["provider"][provider_id]["options"]
    assert options["baseURL"] == base_url
    assert options["apiKey"] == token


@when(parsers.parse('I build the OpenCode egress config expecting a credential leak guard for credential "{credential_env}"'))
def step_build_opencode_config_leak(ctx: dict[str, Any], credential_env: str) -> None:
    try:
        build_opencode_egress_config(
            broker_proxy_base_url="http://broker.local/proxy",
            token="fecb1_bdd_token",
            existing_content=ctx.get("existing_opencode"),
            credential_env_names=[credential_env],
        )
    except ProviderCredentialLeakError as exc:
        ctx["opencode_leak"] = exc
    else:
        ctx["opencode_leak"] = None


@then("the OpenCode config guard rejects the provider apiKey")
def step_opencode_config_rejects_foreign_key(ctx: dict[str, Any]) -> None:
    error = ctx["opencode_leak"]
    assert error is not None
    assert any(finding.kind == "provider_api_key" and finding.surface == SURFACE_CONFIGURATION for finding in error.findings)


@when(parsers.parse('I POST the broker proxy for run "{run_id}" credential "{credential_env}" upstream "{upstream_path}" with the minted token'))
def step_post_proxy(
    ctx: dict[str, Any],
    run_id: str,
    credential_env: str,
    upstream_path: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reset_default_egress_broker()
    try:
        monkeypatch.setattr(egress_route, "default_egress_broker", lambda: ctx["broker"])
        fake_client = _FakeClient()
        ctx["fake_client"] = fake_client

        async def _pinned_client(*args: Any, **kwargs: Any) -> _FakeClient:
            return fake_client

        monkeypatch.setattr(egress_route, "pinned_async_client", _pinned_client)
        ctx["proxy_response"] = TestClient(app).post(
            f"/api/v1/egress/broker/{run_id}/proxy/{credential_env}/{upstream_path}",
            headers={"Authorization": f"Bearer {ctx['token']}"},
            content=b'{"model":"demo"}',
        )
    finally:
        reset_default_egress_broker()


@then(parsers.parse("the proxy responds with status {status_code:d}"))
def step_proxy_status(ctx: dict[str, Any], status_code: int) -> None:
    assert ctx["proxy_response"].status_code == status_code


@then(parsers.parse('the upstream request targets "{url}"'))
def step_upstream_target(ctx: dict[str, Any], url: str) -> None:
    requests = ctx["fake_client"].requests
    assert len(requests) == 1
    assert requests[0]["url"] == url


@then(parsers.parse('the upstream request injects header "{name}" with "{value}"'))
def step_upstream_header(ctx: dict[str, Any], name: str, value: str) -> None:
    requests = ctx["fake_client"].requests
    assert len(requests) == 1
    assert requests[0]["headers"][name] == value


@then("the upstream request does not contain the broker token")
def step_upstream_no_token(ctx: dict[str, Any]) -> None:
    requests = ctx["fake_client"].requests
    assert len(requests) == 1
    assert ctx["token"] not in str(requests[0])


@then("the proxy returns the upstream response body")
def step_proxy_body(ctx: dict[str, Any]) -> None:
    assert ctx["proxy_response"].json() == {"id": "chatcmpl-bdd"}


@then("no upstream request is sent")
def step_no_upstream_request(ctx: dict[str, Any]) -> None:
    assert not ctx["fake_client"].requests
