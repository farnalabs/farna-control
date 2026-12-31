"""Okta directory reads with an API service app (OAuth ``private_key_jwt``).

Needs the ``okta.users.read`` and ``okta.groups.read`` scopes. Not verified
against a real Okta organisation.
"""

from __future__ import annotations

import asyncio
import re
import time
import uuid
from collections.abc import Sequence
from typing import Any, Final

import httpx
import jwt

from farna.core.directory_check.base import (
    MAX_PAGES,
    ClientFactory,
    DirectoryError,
    DirectoryProvider,
    DirectorySnapshot,
    DirectoryUser,
    Sleep,
    checked_next_link,
    default_client_factory,
    json_body,
    object_id,
    request_token,
    send,
)

SCOPES: Final[str] = "okta.users.read okta.groups.read"
_DOMAIN_RE: Final[re.Pattern[str]] = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+(?:okta\.com|oktapreview\.com|okta-emea\.com)")
_DISABLED_STATUSES: Final[frozenset[str]] = frozenset({"SUSPENDED", "DEPROVISIONED"})
_ENABLED_STATUSES: Final[frozenset[str]] = frozenset({"STAGED", "PROVISIONED", "ACTIVE", "RECOVERY", "PASSWORD_EXPIRED", "LOCKED_OUT"})
_PAGE_SIZE: Final[int] = 200


def is_okta_domain(value: str) -> bool:
    """A bare Okta host name: no scheme, userinfo, port or path."""
    return len(value) <= 253 and _DOMAIN_RE.fullmatch(value) is not None


def _user(item: object) -> DirectoryUser:
    user_id = object_id(item)
    record: dict[str, Any] = item  # type: ignore[assignment]  # object_id proved it is a dict
    status = record.get("status")
    profile = record.get("profile")
    if status not in _DISABLED_STATUSES and status not in _ENABLED_STATUSES:
        raise DirectoryError("malformed_response")
    if not isinstance(profile, dict):
        raise DirectoryError("malformed_response")
    emails = tuple(value for key in ("email", "login") if isinstance(value := profile.get(key), str) and value)
    return DirectoryUser(id=user_id, disabled=status in _DISABLED_STATUSES, emails=emails)


class OktaDirectory(DirectoryProvider):
    def __init__(
        self,
        *,
        domain: str,
        client_id: str,
        private_key: str,
        key_id: str | None = None,
        client_factory: ClientFactory = default_client_factory,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        if not is_okta_domain(domain):
            raise DirectoryError("invalid_configuration")
        self._domain = domain
        self._client_id = client_id
        self._private_key = private_key
        self._key_id = key_id
        self._client_factory = client_factory
        self._sleep = sleep

    def _assertion(self, audience: str) -> str:
        now = int(time.time())
        claims = {"iss": self._client_id, "sub": self._client_id, "aud": audience, "iat": now, "exp": now + 300, "jti": str(uuid.uuid4())}
        headers = {"kid": self._key_id} if self._key_id else None
        try:
            return jwt.encode(claims, self._private_key, algorithm="RS256", headers=headers)
        except (ValueError, TypeError, jwt.PyJWTError) as exc:
            raise DirectoryError("credential_unreadable") from exc

    async def _pages(self, client: httpx.AsyncClient, url: str, token: str) -> list[object]:
        items: list[object] = []
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        for _ in range(MAX_PAGES):
            response = await send(client, client.build_request("GET", url, headers=headers), sleep=self._sleep)
            body = json_body(response)
            if not isinstance(body, list):
                raise DirectoryError("malformed_response")
            items.extend(body)
            link = response.links.get("next")
            if link is None:
                return items
            url = checked_next_link(link.get("url"), self._domain)
        raise DirectoryError("page_limit")

    async def fetch(self, group_ids: Sequence[str]) -> DirectorySnapshot:
        base = f"https://{self._domain}"
        token_url = f"{base}/oauth2/v1/token"
        async with await self._client_factory(base) as client:
            token = await request_token(
                client,
                token_url,
                {
                    "grant_type": "client_credentials",
                    "scope": SCOPES,
                    "client_assertion_type": "urn:ietf:params:oauth:client-assertion-type:jwt-bearer",
                    "client_assertion": self._assertion(token_url),
                },
                sleep=self._sleep,
            )
            # The plain listing leaves out deactivated users, so they are read separately.
            raw = await self._pages(client, f"{base}/api/v1/users?limit={_PAGE_SIZE}", token)
            raw += await self._pages(client, f"{base}/api/v1/users?limit={_PAGE_SIZE}&filter=status+eq+%22DEPROVISIONED%22", token)
            users = {user.id: user for user in map(_user, raw)}
            members: dict[str, frozenset[str]] = {}
            for group_id in group_ids:
                listed = [_user(item) for item in await self._pages(client, f"{base}/api/v1/groups/{group_id}/users?limit={_PAGE_SIZE}", token)]
                for user in listed:
                    users.setdefault(user.id, user)
                members[group_id] = frozenset(user.id for user in listed)
        return DirectorySnapshot(users=users, group_members=members)
