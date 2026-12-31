"""What both directory providers share: the read interface, errors and HTTP rules.

Every read either returns a complete answer or raises
:class:`DirectoryError`. A partial answer would look like members had been
removed, so nothing here ever returns what it managed to read before a failure.
Errors carry a fixed code only, never a provider response body.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Final
from urllib.parse import urlsplit

import httpx

from farna.core.ssrf import pinned_async_client

_log = logging.getLogger(__name__)

PROVIDER_OKTA: Final[str] = "okta"
PROVIDER_ENTRA: Final[str] = "entra"
MATCH_ID: Final[str] = "id"
MATCH_MAIL_NICKNAME: Final[str] = "mail_nickname"

MAX_PAGES: Final[int] = 1000
MAX_RATE_LIMIT_RETRIES: Final[int] = 4
MAX_RATE_LIMIT_WAIT_SECONDS: Final[float] = 60.0
REQUEST_TIMEOUT: Final[httpx.Timeout] = httpx.Timeout(20.0, connect=5.0)

ClientFactory = Callable[[str], Awaitable[httpx.AsyncClient]]
Sleep = Callable[[float], Awaitable[None]]


class DirectoryError(Exception):
    """A directory read failed. ``code`` is one of a fixed, storable set."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True, slots=True)
class DirectoryUser:
    """One user as the directory reports it."""

    id: str
    disabled: bool
    emails: tuple[str, ...] = ()
    mail_nickname: str | None = None


@dataclass(frozen=True, slots=True)
class DirectorySnapshot:
    """A complete read: every user, and the direct user members of each asked-for group."""

    users: dict[str, DirectoryUser] = field(default_factory=dict)
    group_members: dict[str, frozenset[str]] = field(default_factory=dict)


class DirectoryProvider(ABC):
    """One identity provider's directory, read only."""

    @abstractmethod
    async def fetch(self, group_ids: Sequence[str]) -> DirectorySnapshot:
        """Read all users and the direct members of ``group_ids``, or raise."""


async def default_client_factory(url: str) -> httpx.AsyncClient:
    """SSRF-pinned client for ``url``; redirects are not followed."""
    try:
        return await pinned_async_client(url, follow_redirects=False, timeout=REQUEST_TIMEOUT, connector_type="directory_check")
    except ValueError as exc:
        raise DirectoryError("blocked_address") from exc


def checked_next_link(url: object, host: str) -> str:
    """Accept a pagination link only on https and exactly the expected host."""
    if not isinstance(url, str):
        raise DirectoryError("malformed_response")
    try:
        parts = urlsplit(url)
    except ValueError as exc:
        raise DirectoryError("unsafe_next_link") from exc
    if parts.scheme != "https" or parts.netloc != host:
        raise DirectoryError("unsafe_next_link")
    return url


def _rate_limit_wait(response: httpx.Response, attempt: int) -> float:
    """Seconds to wait after a 429: ``Retry-After``, Okta's reset epoch, or backoff."""
    retry_after = response.headers.get("retry-after", "")
    reset = response.headers.get("x-rate-limit-reset", "")
    if retry_after.isdigit():
        return float(retry_after)
    if reset.isdigit():
        return max(1.0, float(reset) - time.time())
    return math.pow(2, attempt + 1)


def _status_error(status_code: int) -> str:
    codes = {401: "auth_failed", 403: "forbidden", 404: "not_found"}
    if status_code in codes:
        return codes[status_code]
    if 300 <= status_code < 400:
        return "redirect"
    return "provider_error"


async def send(client: httpx.AsyncClient, request: httpx.Request, *, sleep: Sleep = asyncio.sleep) -> httpx.Response:
    """Send one request, retrying only 429, and return a 200 response or raise."""
    for attempt in range(MAX_RATE_LIMIT_RETRIES + 1):
        try:
            response = await client.send(request, follow_redirects=False)
        except httpx.TimeoutException as exc:
            raise DirectoryError("timeout") from exc
        except httpx.HTTPError as exc:
            raise DirectoryError("network_error") from exc
        if response.status_code == 200:
            return response
        if response.status_code != 429:
            _log.warning("directory_check.http_status", extra={"status_code": response.status_code, "host": request.url.host})
            raise DirectoryError(_status_error(response.status_code))
        wait = _rate_limit_wait(response, attempt)
        if attempt == MAX_RATE_LIMIT_RETRIES or wait > MAX_RATE_LIMIT_WAIT_SECONDS:
            break
        await sleep(wait)
    raise DirectoryError("rate_limited")


def json_body(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError as exc:
        raise DirectoryError("malformed_response") from exc


def token_from(response: httpx.Response) -> str:
    body = json_body(response)
    token = body.get("access_token") if isinstance(body, dict) else None
    if not isinstance(token, str) or not token:
        raise DirectoryError("auth_failed")
    return token


async def request_token(client: httpx.AsyncClient, url: str, data: dict[str, str], *, sleep: Sleep) -> str:
    """Run a client-credentials token request; any refusal is ``auth_failed``."""
    try:
        response = await send(client, client.build_request("POST", url, data=data), sleep=sleep)
    except DirectoryError as exc:
        if exc.code in {"provider_error", "not_found", "forbidden"}:
            raise DirectoryError("auth_failed") from exc
        raise
    return token_from(response)


def object_id(item: object) -> str:
    """The ``id`` of a directory object, or fail the read."""
    if not isinstance(item, dict):
        raise DirectoryError("malformed_response")
    value = item.get("id")
    if not isinstance(value, str) or not value:
        raise DirectoryError("malformed_response")
    return value
