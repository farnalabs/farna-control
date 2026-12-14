"""``AuthRateLimitMiddleware._client_ip`` delegates to the shared request-IP helper.

The auth and SCIM lockouts key source IPs the same way, so the auth middleware's
``_client_ip`` resolves the peer address (preferring ``request.client.host`` over
the attacker-controlled ``X-Forwarded-For``) through the one shared helper.
"""

from __future__ import annotations

from starlette.requests import Request

from farna.api.middleware.rate_limiter import AuthRateLimitMiddleware


def _request(*, client: tuple[str, int] | None, headers: list[tuple[bytes, bytes]] | None = None) -> Request:
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/api/v1/auth/login",
            "headers": headers or [],
            "client": client,
        }
    )


def test_client_ip_prefers_the_peer_address() -> None:
    request = _request(client=("198.51.100.7", 1234), headers=[(b"x-forwarded-for", b"203.0.113.5")])
    assert AuthRateLimitMiddleware._client_ip(request) == "198.51.100.7"


def test_client_ip_falls_back_to_the_forwarded_header() -> None:
    request = _request(client=None, headers=[(b"x-forwarded-for", b"203.0.113.5, 10.0.0.1")])
    assert AuthRateLimitMiddleware._client_ip(request) == "203.0.113.5"
