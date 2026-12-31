"""Hand-written directory responses served through ``httpx.MockTransport``."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import httpx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

OKTA_DOMAIN = "acme.okta.com"
TENANT_ID = "11111111-2222-3333-4444-555555555555"
GROUP_ID = "00g1"
Handler = Callable[[httpx.Request], httpx.Response]


def private_key_pem() -> str:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()


class Recorder:
    """A client factory over one handler that keeps every request it served."""

    def __init__(self, handler: Handler) -> None:
        self.requests: list[httpx.Request] = []
        self.sleeps: list[float] = []
        self._handler = handler

    def _serve(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self._handler(request)

    async def client(self, _url: str) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self._serve))

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)


def okta_user(user_id: str, email: str, status: str = "ACTIVE") -> dict[str, Any]:
    return {"id": user_id, "status": status, "profile": {"login": email, "email": email}}


def entra_user(user_id: str, email: str, *, enabled: bool = True, nickname: str | None = None) -> dict[str, Any]:
    return {
        "@odata.type": "#microsoft.graph.user",
        "id": user_id,
        "userPrincipalName": email,
        "mail": email,
        "mailNickname": nickname,
        "accountEnabled": enabled,
    }


def okta_handler(*, users: list[dict[str, Any]], members: list[dict[str, Any]], deprovisioned: list[dict[str, Any]] | None = None) -> Handler:
    def handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/oauth2/v1/token":
            return httpx.Response(200, json={"access_token": "tok"})
        if path == "/api/v1/users":
            return httpx.Response(200, json=(deprovisioned or []) if "filter" in request.url.params else users)
        if path == f"/api/v1/groups/{GROUP_ID}/users":
            return httpx.Response(200, json=members)
        return httpx.Response(404, json={})

    return handle


def entra_handler(*, users: list[dict[str, Any]], members: list[dict[str, Any]]) -> Handler:
    def handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/oauth2/v2.0/token"):
            return httpx.Response(200, json={"access_token": "tok"})
        if path == "/v1.0/users":
            return httpx.Response(200, json={"value": users})
        if path == f"/v1.0/groups/{GROUP_ID}/members":
            return httpx.Response(200, json={"value": members})
        return httpx.Response(404, json={})

    return handle
