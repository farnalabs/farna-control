"""ADR 070 §5 credential-scope derivation: the server-side principal ONLY.

``app.credential_scope`` is the org-scoped-credential arm the ADR 070 §5 team
predicate will read as ``current_setting('app.credential_scope', true) = 'org'``.
Its value is derived ONLY from the resolved principal binding — never from
request input. The API-key management request bodies carry a client ``team_id``
field; it persists a key row and never reaches this derivation.
"""

from __future__ import annotations

import inspect
import uuid
from types import SimpleNamespace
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
    from farna.auth.api_key import KEY_SCOPE_ORG

    principal = _principal(via_api_key=True, key_scope="org")

    assert credential_scope_for_principal(principal) == CREDENTIAL_SCOPE_ORG
    assert CREDENTIAL_SCOPE_ORG == KEY_SCOPE_ORG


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
    """The derivation follows the server-bound key row, never a request body.

    ``_bind_api_key_principal`` builds the principal from the validated key row;
    ``ApiKeyCreate`` / ``ApiKeyUpdate`` carry a client ``team_id`` that persists
    a key row and never enters the binding.
    """
    from farna.auth.dependencies import _bind_api_key_principal

    def _key_row(team_id: uuid.UUID | None) -> SimpleNamespace:
        return SimpleNamespace(
            name="ci",
            organisation_id=_ORG_ID,
            account_id=_ACCOUNT_ID,
            role="operator",
            scope="org",
            team_id=team_id,
        )

    org_key_principal = _bind_api_key_principal(None, _key_row(None), "operator", None)
    team_key_principal = _bind_api_key_principal(None, _key_row(_TEAM_ID), "operator", None)
    create_body = ApiKeyCreate(name="ci", team_id=str(_OTHER_TEAM_ID))
    update_body = ApiKeyUpdate(team_id=None)

    assert create_body.team_id == str(_OTHER_TEAM_ID)
    assert update_body.team_id is None
    assert credential_scope_for_principal(org_key_principal) == CREDENTIAL_SCOPE_ORG
    assert credential_scope_for_principal(team_key_principal) is None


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
