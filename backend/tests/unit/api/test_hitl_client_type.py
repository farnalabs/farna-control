"""FAR-611 / FAR-3152: the HITL credential-class domain is honest.

``_client_type`` records the credential class the caller can actually
distinguish: ``browser`` for a browser JWT login, ``programmatic`` for a
non-browser (programmatic) JWT, and ``api_key`` for an ``mk_`` API key. MCP
callers stamp ``mcp`` themselves in ``mcp_tools/hitl.py`` -- that is a transport,
not the underlying credential. A programmatic JWT must never be mislabelled as a
browser (FAR-609).
"""

from __future__ import annotations

import uuid

from farna.api.routes.hitl import _client_type
from farna.auth.jwt import TenantPrincipal

_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_USER_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")


def _principal(*, via_api_key: bool, client_kind: str) -> TenantPrincipal:
    return TenantPrincipal(
        username="cr",
        organisation_id=_ORG_ID,
        account_id=_USER_ID,
        org_role="operator",
        via_api_key=via_api_key,
        client_kind=client_kind,
    )


def test_browser_jwt_surfaces_as_browser() -> None:
    assert _client_type(_principal(via_api_key=False, client_kind="browser")) == "browser"


def test_programmatic_jwt_surfaces_as_programmatic() -> None:
    """A non-browser JWT is recorded as its actual class, never 'browser'."""
    assert _client_type(_principal(via_api_key=False, client_kind="programmatic")) == "programmatic"


def test_api_key_surfaces_as_api_key() -> None:
    assert _client_type(_principal(via_api_key=True, client_kind="browser")) == "api_key"
