"""Microsoft Entra ID directory reads through Microsoft Graph (client credentials).

Needs the ``User.Read.All`` and ``GroupMember.Read.All`` application
permissions. Not verified against a real Entra tenant.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Sequence
from typing import Any, Final

import httpx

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

LOGIN_HOST: Final[str] = "login.microsoftonline.com"
GRAPH_HOST: Final[str] = "graph.microsoft.com"
_GRAPH: Final[str] = f"https://{GRAPH_HOST}/v1.0"
_SELECT: Final[str] = "id,displayName,userPrincipalName,mail,mailNickname,accountEnabled"
_PAGE_SIZE: Final[int] = 999
_USER_TYPE: Final[str] = "#microsoft.graph.user"
_UNREAD_KEYS: Final[frozenset[str]] = frozenset({"id", "@odata.type"})


def is_tenant_id(value: str) -> bool:
    """A tenant id in canonical UUID form, so it can only ever be one path segment."""
    try:
        return str(uuid.UUID(value)) == value.lower()
    except ValueError:
        return False


def _user(item: object) -> DirectoryUser:
    user_id = object_id(item)
    record: dict[str, Any] = item  # type: ignore[assignment]  # object_id proved it is a dict
    enabled = record.get("accountEnabled")
    if not isinstance(enabled, bool):
        raise DirectoryError("malformed_response")
    emails = tuple(value for key in ("mail", "userPrincipalName") if isinstance(value := record.get(key), str) and value)
    nickname = record.get("mailNickname")
    return DirectoryUser(id=user_id, disabled=not enabled, emails=emails, mail_nickname=nickname if isinstance(nickname, str) else None)


def _member(item: object) -> DirectoryUser | None:
    """A direct member that is a user, or ``None`` for another object type.

    Graph returns only ``id`` and ``@odata.type`` for an object the app may not
    read. That is a failed read, not an empty one.
    """
    object_id(item)
    record: dict[str, Any] = item  # type: ignore[assignment]  # object_id proved it is a dict
    if all(value is None for key, value in record.items() if key not in _UNREAD_KEYS):
        raise DirectoryError("insufficient_permission")
    kind = record.get("@odata.type")
    if not isinstance(kind, str):
        raise DirectoryError("malformed_response")
    return _user(record) if kind == _USER_TYPE else None


class EntraDirectory(DirectoryProvider):
    def __init__(
        self,
        *,
        tenant_id: str,
        client_id: str,
        client_secret: str,
        client_factory: ClientFactory = default_client_factory,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        if not is_tenant_id(tenant_id):
            raise DirectoryError("invalid_configuration")
        self._tenant_id = tenant_id
        self._client_id = client_id
        self._client_secret = client_secret
        self._client_factory = client_factory
        self._sleep = sleep

    async def _token(self) -> str:
        url = f"https://{LOGIN_HOST}/{self._tenant_id}/oauth2/v2.0/token"
        async with await self._client_factory(url) as client:
            return await request_token(
                client,
                url,
                {
                    "grant_type": "client_credentials",
                    "client_id": self._client_id,
                    "client_secret": self._client_secret,
                    "scope": f"https://{GRAPH_HOST}/.default",
                },
                sleep=self._sleep,
            )

    async def _pages(self, client: httpx.AsyncClient, url: str, token: str) -> list[object]:
        items: list[object] = []
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        for _ in range(MAX_PAGES):
            body = json_body(await send(client, client.build_request("GET", url, headers=headers), sleep=self._sleep))
            if not isinstance(body, dict) or not isinstance(body.get("value"), list):
                raise DirectoryError("malformed_response")
            items.extend(body["value"])
            if "@odata.nextLink" not in body:
                return items
            url = checked_next_link(body["@odata.nextLink"], GRAPH_HOST)
        raise DirectoryError("page_limit")

    async def fetch(self, group_ids: Sequence[str]) -> DirectorySnapshot:
        token = await self._token()
        query = f"$select={_SELECT}&$top={_PAGE_SIZE}"
        async with await self._client_factory(_GRAPH) as client:
            users = {user.id: user for user in map(_user, await self._pages(client, f"{_GRAPH}/users?{query}", token))}
            members: dict[str, frozenset[str]] = {}
            for group_id in group_ids:
                raw = await self._pages(client, f"{_GRAPH}/groups/{group_id}/members?{query}", token)
                listed = [user for user in map(_member, raw) if user is not None]
                for user in listed:
                    users.setdefault(user.id, user)
                members[group_id] = frozenset(user.id for user in listed)
        return DirectorySnapshot(users=users, group_members=members)
