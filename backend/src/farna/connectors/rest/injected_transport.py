from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import httpx


def injected_transport_client(
    transport: httpx.AsyncBaseTransport,
    *,
    base_url: str | None = None,
    headers: Mapping[str, str] | None = None,
    **client_kwargs: Any,
) -> httpx.AsyncClient:
    if base_url is not None:
        client_kwargs["base_url"] = base_url
    if headers is not None:
        client_kwargs["headers"] = headers
    return httpx.AsyncClient(transport=transport, **client_kwargs)


__all__ = ["injected_transport_client"]
