"""Directory reads: complete or failed, never partial (FAR-3735)."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qs

import httpx
import jwt
import pytest

from farna.core.directory_check import base
from farna.core.directory_check.base import DirectoryError
from farna.core.directory_check.entra import EntraDirectory, is_tenant_id
from farna.core.directory_check.okta import OktaDirectory, is_okta_domain
from tests.unit.core.directory_check.fakes import (
    GROUP_ID,
    OKTA_DOMAIN,
    TENANT_ID,
    Handler,
    Recorder,
    entra_handler,
    entra_user,
    okta_handler,
    okta_user,
    private_key_pem,
)

KEY = private_key_pem()


def okta(recorder: Recorder, **overrides: Any) -> OktaDirectory:
    values: dict[str, Any] = {"domain": OKTA_DOMAIN, "client_id": "0oa1", "private_key": KEY, "key_id": "kid-1"}
    values.update(overrides)
    return OktaDirectory(client_factory=recorder.client, sleep=recorder.sleep, **values)


def entra(recorder: Recorder) -> EntraDirectory:
    return EntraDirectory(tenant_id=TENANT_ID, client_id="app", client_secret="s3cret", client_factory=recorder.client, sleep=recorder.sleep)


async def error_code(provider: OktaDirectory | EntraDirectory) -> str:
    with pytest.raises(DirectoryError) as caught:
        await provider.fetch([GROUP_ID])
    return caught.value.code


def after_token(provider: str, handle: Handler) -> Handler:
    """Serve the token, then hand every other request to ``handle``."""

    def serve(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/token"):
            return httpx.Response(200, json={"access_token": "tok"})
        return handle(request)

    return serve


async def test_okta_reads_every_page_and_deprovisioned_users() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path != "/api/v1/users" or "filter" in request.url.params:
            return okta_handler(users=[], members=[okta_user("u2", "b@x.io")], deprovisioned=[okta_user("u3", "c@x.io", "DEPROVISIONED")])(request)
        if "after" in request.url.params:
            return httpx.Response(200, json=[okta_user("u2", "b@x.io", "SUSPENDED")])
        next_url = f"https://{OKTA_DOMAIN}/api/v1/users?after=u1"
        return httpx.Response(200, json=[okta_user("u1", "a@x.io")], headers=[("link", f'<https://{OKTA_DOMAIN}/api/v1/users>; rel="self"'), ("link", f'<{next_url}>; rel="next"')])

    recorder = Recorder(after_token("okta", handle))

    snapshot = await okta(recorder).fetch([GROUP_ID])

    assert {user.id: user.disabled for user in snapshot.users.values()} == {"u1": False, "u2": True, "u3": True}
    assert snapshot.group_members == {GROUP_ID: frozenset({"u2"})}


async def test_okta_token_request_is_a_signed_client_assertion() -> None:
    recorder = Recorder(okta_handler(users=[], members=[okta_user("u9", "z@x.io")]))

    snapshot = await okta(recorder).fetch([GROUP_ID])

    form = parse_qs(recorder.requests[0].content.decode())
    assertion = form["client_assertion"][0]
    claims = jwt.decode(assertion, options={"verify_signature": False})
    assert form["scope"] == ["okta.users.read okta.groups.read"]
    assert (claims["iss"], claims["sub"], claims["aud"]) == ("0oa1", "0oa1", f"https://{OKTA_DOMAIN}/oauth2/v1/token")
    assert jwt.get_unverified_header(assertion)["kid"] == "kid-1"
    assert set(snapshot.users) == {"u9"}


async def test_okta_without_a_key_id_sends_no_kid() -> None:
    recorder = Recorder(okta_handler(users=[], members=[]))

    await okta(recorder, key_id=None).fetch([])

    assert "kid" not in jwt.get_unverified_header(parse_qs(recorder.requests[0].content.decode())["client_assertion"][0])


async def test_okta_unusable_private_key_fails() -> None:
    recorder = Recorder(okta_handler(users=[], members=[]))

    assert await error_code(okta(recorder, private_key="not a key")) == "credential_unreadable"


@pytest.mark.parametrize(
    "user",
    [
        "u1",
        {"status": "ACTIVE", "profile": {}},
        {"id": "u1", "status": "ELSE", "profile": {}},
        {"id": "u1", "status": "ACTIVE"},
    ],
)
async def test_okta_malformed_user_fails_the_read(user: Any) -> None:
    recorder = Recorder(okta_handler(users=[user], members=[]))

    assert await error_code(okta(recorder)) == "malformed_response"


async def test_okta_non_list_page_fails() -> None:
    recorder = Recorder(after_token("okta", lambda _r: httpx.Response(200, json={"errorCode": "x"})))

    assert await error_code(okta(recorder)) == "malformed_response"


async def test_okta_non_json_page_fails() -> None:
    recorder = Recorder(after_token("okta", lambda _r: httpx.Response(200, content=b"<html>")))

    assert await error_code(okta(recorder)) == "malformed_response"


@pytest.mark.parametrize(
    "link",
    [
        "https://evil.example.com/api/v1/users",
        f"http://{OKTA_DOMAIN}/api/v1/users",
        f"https://{OKTA_DOMAIN}:8443/api/v1/users",
        f"https://user@{OKTA_DOMAIN}/api/v1/users",
        "https://[broken/api/v1/users",
    ],
)
async def test_okta_off_host_next_link_is_not_followed(link: str) -> None:
    recorder = Recorder(after_token("okta", lambda _r: httpx.Response(200, json=[], headers={"link": f'<{link}>; rel="next"'})))

    assert await error_code(okta(recorder)) == "unsafe_next_link"
    assert len(recorder.requests) == 2


async def test_endless_pagination_hits_the_page_cap() -> None:
    link = f'<https://{OKTA_DOMAIN}/api/v1/users?after=1>; rel="next"'
    recorder = Recorder(after_token("okta", lambda _r: httpx.Response(200, json=[], headers={"link": link})))

    with patch("farna.core.directory_check.okta.MAX_PAGES", 3):
        assert await error_code(okta(recorder)) == "page_limit"


@pytest.mark.parametrize(
    ("status_code", "code"),
    [(401, "auth_failed"), (403, "forbidden"), (404, "not_found"), (302, "redirect"), (500, "provider_error")],
)
async def test_http_failure_mid_pagination_fails_the_whole_read(status_code: int, code: str) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        if "after" in request.url.params:
            return httpx.Response(status_code, json={"error": "secret detail"}, headers={"location": "https://evil.example.com"})
        return httpx.Response(200, json=[okta_user("u1", "a@x.io")], headers={"link": f'<https://{OKTA_DOMAIN}/api/v1/users?after=1>; rel="next"'})

    recorder = Recorder(after_token("okta", handle))

    assert await error_code(okta(recorder)) == code
    assert all(request.url.host == OKTA_DOMAIN for request in recorder.requests)


@pytest.mark.parametrize(
    ("raised", "code"),
    [(httpx.ReadTimeout("slow"), "timeout"), (httpx.ConnectError("down"), "network_error")],
)
async def test_transport_failure_fails_the_read(raised: Exception, code: str) -> None:
    def handle(_request: httpx.Request) -> httpx.Response:
        raise raised

    assert await error_code(okta(Recorder(after_token("okta", handle)))) == code


@pytest.mark.parametrize(("status_code", "code"), [(400, "auth_failed"), (401, "auth_failed"), (403, "auth_failed"), (500, "auth_failed")])
async def test_refused_token_request_is_auth_failed(status_code: int, code: str) -> None:
    recorder = Recorder(lambda _r: httpx.Response(status_code, json={}))

    assert await error_code(entra(recorder)) == code


async def test_token_request_timeout_stays_a_timeout() -> None:
    def handle(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("slow")

    assert await error_code(entra(Recorder(handle))) == "timeout"


@pytest.mark.parametrize("body", [{}, {"access_token": ""}, []])
async def test_token_response_without_a_token_is_auth_failed(body: Any) -> None:
    assert await error_code(entra(Recorder(lambda _r: httpx.Response(200, json=body)))) == "auth_failed"


@pytest.mark.parametrize(
    ("headers", "waits"),
    [({"retry-after": "3"}, [3.0]), ({"x-rate-limit-reset": "1"}, [1.0]), ({}, [2.0])],
)
async def test_429_is_waited_out_then_read(headers: dict[str, str], waits: list[float]) -> None:
    served: list[int] = []

    def handle(request: httpx.Request) -> httpx.Response:
        if not served:
            served.append(1)
            return httpx.Response(429, headers=headers)
        return okta_handler(users=[], members=[])(request)

    recorder = Recorder(after_token("okta", handle))

    await okta(recorder).fetch([])

    assert recorder.sleeps == waits


async def test_exhausted_429_backoff_fails() -> None:
    recorder = Recorder(after_token("okta", lambda _r: httpx.Response(429, headers={"retry-after": "1"})))

    assert await error_code(okta(recorder)) == "rate_limited"
    assert len(recorder.sleeps) == base.MAX_RATE_LIMIT_RETRIES


async def test_429_asking_for_too_long_fails_without_waiting() -> None:
    recorder = Recorder(after_token("okta", lambda _r: httpx.Response(429, headers={"retry-after": "3600"})))

    assert await error_code(okta(recorder)) == "rate_limited"
    assert not recorder.sleeps


async def test_entra_follows_next_link_and_keeps_direct_user_members_only() -> None:
    nested = {"@odata.type": "#microsoft.graph.group", "id": "g2", "displayName": "Nested"}

    def handle(request: httpx.Request) -> httpx.Response:
        if "skip" in request.url.params:
            return httpx.Response(200, json={"value": [entra_user("u2", "b@x.io", enabled=False, nickname="bee")]})
        if request.url.path == "/v1.0/users":
            return httpx.Response(200, json={"value": [entra_user("u1", "a@x.io")], "@odata.nextLink": "https://graph.microsoft.com/v1.0/users?skip=1"})
        return entra_handler(users=[], members=[entra_user("u1", "a@x.io"), nested, entra_user("u3", "c@x.io")])(request)

    recorder = Recorder(after_token("entra", handle))

    snapshot = await entra(recorder).fetch([GROUP_ID])

    assert snapshot.group_members == {GROUP_ID: frozenset({"u1", "u3"})}
    assert snapshot.users["u2"].mail_nickname == "bee"
    assert snapshot.users["u2"].disabled
    assert set(snapshot.users) == {"u1", "u2", "u3"}


@pytest.mark.parametrize(
    ("member", "code"),
    [
        ({"@odata.type": "#microsoft.graph.user", "id": "u1"}, "insufficient_permission"),
        ({"@odata.type": "#microsoft.graph.user", "id": "u1", "mail": None, "accountEnabled": None}, "insufficient_permission"),
        ({"id": "u1", "mail": "a@x.io"}, "malformed_response"),
        ({"@odata.type": "#microsoft.graph.user", "id": "u1", "mail": "a@x.io"}, "malformed_response"),
        ({"@odata.type": "#microsoft.graph.user", "mail": "a@x.io"}, "malformed_response"),
    ],
)
async def test_entra_unreadable_or_malformed_member_fails(member: dict[str, Any], code: str) -> None:
    recorder = Recorder(entra_handler(users=[], members=[member]))

    assert await error_code(entra(recorder)) == code


@pytest.mark.parametrize("body", [[], {"value": "x"}, {"value": [], "@odata.nextLink": 5}])
async def test_entra_malformed_page_fails(body: Any) -> None:
    recorder = Recorder(after_token("entra", lambda _r: httpx.Response(200, json=body)))

    assert await error_code(entra(recorder)) == "malformed_response"


async def test_entra_off_host_next_link_fails() -> None:
    body = {"value": [], "@odata.nextLink": "https://graph.microsoft.com.evil.io/v1.0/users"}
    recorder = Recorder(after_token("entra", lambda _r: httpx.Response(200, json=body)))

    assert await error_code(entra(recorder)) == "unsafe_next_link"


async def test_entra_page_cap() -> None:
    body = {"value": [], "@odata.nextLink": "https://graph.microsoft.com/v1.0/users?skip=1"}
    recorder = Recorder(after_token("entra", lambda _r: httpx.Response(200, json=body)))

    with patch("farna.core.directory_check.entra.MAX_PAGES", 2):
        assert await error_code(entra(recorder)) == "page_limit"


@pytest.mark.parametrize(
    "domain",
    [
        "evil.com",
        "okta.com",
        "acme.okta.com.evil.com",
        "acme.okta.com:8443",
        "user@acme.okta.com",
        "acme.okta.com/path",
        "https://acme.okta.com",
        "acme.okta.com\n",
        "169.254.169.254",
        "a" * 250 + ".okta.com",
    ],
    ids=[
        "other-domain",
        "bare-okta",
        "suffix-spoof",
        "port",
        "userinfo",
        "path",
        "scheme",
        "newline",
        "ip-address",
        "too-long",
    ],
)
def test_hostile_okta_domain_is_refused(domain: str) -> None:
    assert not is_okta_domain(domain)
    with pytest.raises(DirectoryError):
        OktaDirectory(domain=domain, client_id="c", private_key=KEY)


@pytest.mark.parametrize("domain", ["acme.okta.com", "acme.oktapreview.com", "acme.okta-emea.com"])
def test_okta_domains_are_accepted(domain: str) -> None:
    assert is_okta_domain(domain)


@pytest.mark.parametrize("tenant", ["common", "../evil", "11111111222233334444555555555555", f"{TENANT_ID}/x", ""])
def test_tenant_id_must_be_a_canonical_uuid(tenant: str) -> None:
    assert not is_tenant_id(tenant)
    with pytest.raises(DirectoryError):
        EntraDirectory(tenant_id=tenant, client_id="c", client_secret="s")


async def test_default_client_factory_pins_without_redirects() -> None:
    client = httpx.AsyncClient()

    async def fake(url: str, **kwargs: Any) -> httpx.AsyncClient:
        assert (url, kwargs["follow_redirects"]) == ("https://acme.okta.com", False)
        return client

    with patch.object(base, "pinned_async_client", new=fake):
        assert await base.default_client_factory("https://acme.okta.com") is client
    await client.aclose()


async def test_default_client_factory_reports_a_blocked_address() -> None:
    with patch.object(base, "pinned_async_client", side_effect=ValueError("private address")), pytest.raises(DirectoryError) as caught:
        await base.default_client_factory("https://acme.okta.com")

    assert caught.value.code == "blocked_address"
