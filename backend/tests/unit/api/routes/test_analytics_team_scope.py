"""Unit tests for the analytics route team-boundary resolver (#1795).

``_resolve_scoped_team_ids`` is the fail-closed boundary that a non-admin
caller's analytics queries are constrained to:
* an org admin is unscoped (``None``) — no session is opened,
* any other caller gets the tuple of their OWN ``TeamMembership.team_id``
  rows, resolved inside a session pinned to the caller's org (``set_rls_org``),
* a team-scoped credential (``TenantPrincipal.team_id``) is narrowed to that
  one team — the credential's own hard boundary, applied on top of membership
  so the invariant holds whichever dependency guards the route,
* a DB failure is a 503, never an unconstrained boundary.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from sqlalchemy.exc import SQLAlchemyError

from farna.api.routes import analytics as analytics_routes

_ORG = uuid.uuid4()
_ACCOUNT = uuid.uuid4()
_TEAM_A = uuid.uuid4()
_TEAM_B = uuid.uuid4()


class _Ctx:
    async def __aenter__(self) -> Any:
        return self

    async def __aexit__(self, *exc_info: object) -> bool:
        return False


def _principal(org_role: str = "viewer") -> SimpleNamespace:
    return SimpleNamespace(
        organisation_id=_ORG,
        account_id=_ACCOUNT,
        org_role=org_role,
    )


def _team_scoped_principal(team_id: uuid.UUID, org_role: str = "viewer") -> SimpleNamespace:
    """A team-scoped credential principal — the ``TeamPrincipal.team_id`` shape.

    Built from ``_principal()`` and given ``team_id`` afterwards so the
    attribute-ABSENT stand-in (a principal shape the production class always
    carries, but lightweight test doubles do not) stays covered above.
    """
    principal = _principal(org_role)
    principal.team_id = team_id
    return principal


def _factory(exec_result: Any = None, exc: Exception | None = None) -> MagicMock:
    """A factory returning a session whose execute() yields the given result."""
    session = MagicMock()
    session.begin.return_value = _Ctx()
    if exc is not None:
        session.execute = AsyncMock(side_effect=exc)
    else:
        result = MagicMock()
        result.scalars.return_value.all.return_value = [_TEAM_A, _TEAM_B]
        session.execute = AsyncMock(return_value=result)
    factory = MagicMock()
    factory.return_value.__aenter__ = AsyncMock(return_value=session)
    factory.return_value.__aexit__ = AsyncMock(return_value=False)
    return factory


class TestResolveScopedTeamIds:
    @pytest.mark.anyio
    async def test_org_admin_is_unscoped_without_session(self) -> None:
        factory = _factory()
        result = await analytics_routes._resolve_scoped_team_ids(factory, org_id=_ORG, principal=_principal("admin"))
        assert result is None
        factory.assert_not_called(), "an unscoped (admin) caller must not hit the DB"

    @pytest.mark.anyio
    async def test_member_boundary_is_own_teams_pins_org_rls_context(self) -> None:
        factory = _factory()
        with patch.object(analytics_routes, "set_rls_org", new_callable=AsyncMock) as rls:
            result = await analytics_routes._resolve_scoped_team_ids(factory, org_id=_ORG, principal=_principal())
        assert result == (_TEAM_A, _TEAM_B)
        rls.assert_awaited_once()
        session = factory.return_value.__aenter__.return_value
        session.execute.assert_awaited_once()

    @pytest.mark.anyio
    async def test_db_failure_fails_closed_with_503(self) -> None:
        # A resolver error must NEVER degrade to an unconstrained boundary —
        # the query is denied with 503 instead.
        factory = _factory(exc=SQLAlchemyError("boom"))
        rls = patch.object(analytics_routes, "set_rls_org", new_callable=AsyncMock)
        with rls, pytest.raises(HTTPException) as excinfo:
            await analytics_routes._resolve_scoped_team_ids(factory, org_id=_ORG, principal=_principal())
        assert excinfo.value.status_code == 503

    @pytest.mark.anyio
    async def test_member_without_account_id_is_empty_boundary(self) -> None:
        principal = _principal()
        principal.account_id = None
        factory = _factory()
        result = await analytics_routes._resolve_scoped_team_ids(factory, org_id=_ORG, principal=principal)
        assert result == ()
        factory.assert_not_called()

    @pytest.mark.anyio
    async def test_org_scoped_teamless_api_key_is_unscoped_without_session(self) -> None:
        factory = _factory()
        principal = _principal()
        principal.via_api_key = True
        principal.key_scope = "org"
        principal.team_id = None
        result = await analytics_routes._resolve_scoped_team_ids(factory, org_id=_ORG, principal=principal)
        assert result is None
        factory.assert_not_called()

    @pytest.mark.anyio
    async def test_team_scoped_credential_sees_only_its_own_team(self) -> None:
        """A team-scoped credential is NARROWER than the account's membership.

        The account belongs to teams A and B (the membership read returns both)
        while the credential is bound to team A. The resolved boundary must be
        team A alone: resolving membership only would hand a team-A credential
        team B's analytics rows on an ``mk_``-capable route such as
        ``GET /api/v1/analytics/triage-fallback-rate``.
        """
        factory = _factory()
        principal = _team_scoped_principal(_TEAM_A)
        with patch.object(analytics_routes, "set_rls_org", new_callable=AsyncMock):
            result = await analytics_routes._resolve_scoped_team_ids(factory, org_id=_ORG, principal=principal)
        assert result == (_TEAM_A,)

    @pytest.mark.anyio
    async def test_team_scoped_credential_outside_its_membership_resolves_no_team(self) -> None:
        """A credential bound to a team the account does not belong to resolves no team.

        Fail closed: the intersection is empty, so the SQL boundary degrades to
        org-level (no owning team) rows only — never to the membership set, and
        never to ``None`` (unconstrained).
        """
        outside_team = uuid.uuid4()
        factory = _factory()
        principal = _team_scoped_principal(outside_team)
        with patch.object(analytics_routes, "set_rls_org", new_callable=AsyncMock):
            result = await analytics_routes._resolve_scoped_team_ids(factory, org_id=_ORG, principal=principal)
        assert result == ()

    @pytest.mark.anyio
    async def test_org_wide_jwt_principal_is_unchanged(self) -> None:
        """A browser JWT / org-wide credential carries ``team_id=None`` — no clamp.

        Most analytics routes are JWT-guarded today, so this is the common
        path: it must keep resolving the full membership set.
        """
        factory = _factory()
        principal = _principal()
        principal.team_id = None  # a browser JWT / org-wide key: an unbound credential
        with patch.object(analytics_routes, "set_rls_org", new_callable=AsyncMock):
            result = await analytics_routes._resolve_scoped_team_ids(factory, org_id=_ORG, principal=principal)
        assert result == (_TEAM_A, _TEAM_B)


def test_resolver_docstring_names_the_mk_capable_triage_route() -> None:
    """The team-boundary docstring must name the mk_-capable triage route.

    Most analytics routes are JWT-guarded, but the triage route admits a
    team-scoped mk_ API key through the any-credential gates; the resolver
    docstring must say so and must not claim every route is JWT-guarded.
    """
    doc = " ".join((analytics_routes._resolve_scoped_team_ids.__doc__ or "").split())
    assert "Most analytics routes are JWT-guarded today" in doc
    assert "Every analytics route is JWT-guarded today" not in doc
    assert "GET /api/v1/analytics/triage-fallback-rate" in doc
    assert "require_permission_any_credential" in doc
    assert "require_feature_any_credential" in doc
    assert "``mk_`` API key" in doc
    route_paths = {route.path for route in analytics_routes.router.routes}
    assert "/api/v1/analytics/triage-fallback-rate" in route_paths
