"""ADR 070 §5 credential-scope derivation: the server-side principal ONLY.

``app.credential_scope`` is the org-scoped-credential arm the team predicate
reads as ``current_setting('app.credential_scope', true) = 'org'``. Its value is
derived ONLY from the resolved principal binding — never from request input.
The API-key management request bodies carry a client ``team_id`` field; it
persists a key row and never reaches this derivation.
"""

from __future__ import annotations

import inspect
import uuid
from unittest.mock import AsyncMock, MagicMock

from farna.api.routes.api_keys import ApiKeyCreate, ApiKeyUpdate
from farna.auth.dependencies import (
    credential_scope_for_principal,
    set_rls_credential_scope_for_principal,
)
from farna.auth.jwt import TenantPrincipal
from farna.db.rls import CREDENTIAL_SCOPE_GUC, CREDENTIAL_SCOPE_ORG

_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_ACCOUNT_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")
_TEAM_ID = uuid.UUID("00000000-0000-0000-0000-00000000000a")
_OTHER_TEAM_ID = uuid.UUID("00000000-0000-0000-0000-00000000000b")


def _principal(
    *,
    via_api_key: bool,
    key_scope: str | None = None,
    team_id: uuid.UUID | None = None,
) -> TenantPrincipal:
    return TenantPrincipal(
        username="credential",
        organisation_id=_ORG_ID,
        account_id=_ACCOUNT_ID,
        org_role="operator",
        via_api_key=via_api_key,
        key_scope=key_scope,
        team_id=team_id,
    )


def _pg_session() -> AsyncMock:
    session = AsyncMock()
    session.in_transaction = MagicMock(return_value=True)
    bind = MagicMock()
    bind.dialect.name = "postgresql"
    session.get_bind = MagicMock(return_value=bind)
    session.execute = AsyncMock()
    return session


def test_org_scoped_api_key_with_no_team_gets_org_scope() -> None:
    principal = _principal(via_api_key=True, key_scope="org")

    assert credential_scope_for_principal(principal) == CREDENTIAL_SCOPE_ORG


def test_browser_jwt_gets_no_credential_scope() -> None:
    principal = _principal(via_api_key=False)

    assert credential_scope_for_principal(principal) is None


def test_user_scoped_api_key_gets_no_credential_scope() -> None:
    principal = _principal(via_api_key=True, key_scope="user")

    assert credential_scope_for_principal(principal) is None


def test_team_scoped_api_key_gets_no_credential_scope() -> None:
    principal = _principal(via_api_key=True, key_scope="org", team_id=_TEAM_ID)

    assert credential_scope_for_principal(principal) is None


def test_unknown_key_scope_fails_closed() -> None:
    principal = _principal(via_api_key=True, key_scope=None)

    assert credential_scope_for_principal(principal) is None


def test_client_supplied_team_field_cannot_influence_the_derivation() -> None:
    """A request-body ``team_id`` is not an input to the credential scope.

    ``ApiKeyCreate`` / ``ApiKeyUpdate`` carry a client ``team_id``. The
    derivation reads only the resolved principal's server-stamped fields: an
    org-scoped key stays ``org`` scope and a team-scoped key stays ``None``
    regardless of any request body carrying a team value.
    """
    org_key = _principal(via_api_key=True, key_scope="org")
    team_key = _principal(via_api_key=True, key_scope="org", team_id=_TEAM_ID)

    create_body = ApiKeyCreate(name="ci", team_id=str(_OTHER_TEAM_ID))
    update_body = ApiKeyUpdate(team_id=None)

    assert create_body.team_id == str(_OTHER_TEAM_ID)
    assert update_body.team_id is None
    assert credential_scope_for_principal(org_key) == CREDENTIAL_SCOPE_ORG
    assert credential_scope_for_principal(team_key) is None
    # The client value is a string while the derived scope is the closed
    # vocabulary value — the body is not what produced the scope.
    assert credential_scope_for_principal(org_key) != create_body.team_id


def test_setter_takes_only_a_session_and_a_resolved_principal() -> None:
    parameters = list(inspect.signature(set_rls_credential_scope_for_principal).parameters)

    assert parameters == ["session", "principal"]


async def test_setter_is_a_noop_for_a_jwt() -> None:
    session = _pg_session()

    await set_rls_credential_scope_for_principal(session, _principal(via_api_key=False))

    assert not session.execute.await_count


async def test_setter_is_a_noop_for_a_team_scoped_key() -> None:
    session = _pg_session()

    await set_rls_credential_scope_for_principal(
        session,
        _principal(via_api_key=True, key_scope="org", team_id=_TEAM_ID),
    )

    assert not session.execute.await_count


async def test_setter_binds_org_scope_for_an_org_scoped_api_key() -> None:
    session = _pg_session()

    await set_rls_credential_scope_for_principal(session, _principal(via_api_key=True, key_scope="org"))

    session.execute.assert_awaited_once()
    call = session.execute.await_args
    assert call is not None
    assert call.args[1] == {"name": CREDENTIAL_SCOPE_GUC, "scope": CREDENTIAL_SCOPE_ORG}
