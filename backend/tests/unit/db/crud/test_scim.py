"""Unit tests for SCIM provisioning CRUD (mocked session, no DB)."""

import uuid
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession

_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_ACCOUNT_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")
_TEAM_ID = uuid.UUID("00000000-0000-0000-0000-000000000003")
# FAR-3230: the only values ck_team_memberships_role accepts.
_DB_VALID_TEAM_ROLES = frozenset({"viewer", "runner", "operator"})


@pytest.fixture
def mock_session() -> AsyncMock:
    session = AsyncMock(spec=AsyncSession)
    result = MagicMock()
    result.scalar_one_or_none.return_value = MagicMock()
    session.execute = AsyncMock(return_value=result)
    return session


def _make_account(**overrides: Any) -> MagicMock:
    account = MagicMock()
    account.id = overrides.get("id", _ACCOUNT_ID)
    account.kind = overrides.get("kind", "human")
    account.is_break_glass = overrides.get("is_break_glass", False)
    account.email = overrides.get("email", "scim-user@example.com")
    account.display_name = overrides.get("display_name", "SCIM User")
    account.active = overrides.get("active", True)
    account.password_hash = overrides.get("password_hash", "old-hash")
    return account


def _make_membership(**overrides: Any) -> MagicMock:
    membership = MagicMock()
    membership.id = overrides.get("id", uuid.uuid4())
    membership.account_id = overrides.get("account_id", _ACCOUNT_ID)
    membership.organisation_id = overrides.get("organisation_id", _ORG_ID)
    membership.role = overrides.get("role", "runner")
    membership.deactivated_at = overrides.get("deactivated_at")
    membership.scim_deleted_at = overrides.get("scim_deleted_at")
    membership.scim_external_id = overrides.get("scim_external_id")
    return membership


def _make_team(**overrides: Any) -> MagicMock:
    team = MagicMock()
    team.id = overrides.get("id", _TEAM_ID)
    team.organisation_id = _ORG_ID
    team.name = overrides.get("name", "It Team")
    team.deleted_at = None
    team.scim_external_id = overrides.get("scim_external_id")
    return team


def _count_result(total: int) -> MagicMock:
    result = MagicMock()
    result.scalar = MagicMock(return_value=total)
    return result


def _listing_result(items: list[Any]) -> MagicMock:
    result = MagicMock()
    scalars = MagicMock()
    scalars.all = MagicMock(return_value=items)
    result.scalars = MagicMock(return_value=scalars)
    return result


def _row_listing_result(rows: list[tuple[Any, Any]]) -> MagicMock:
    result = MagicMock()
    result.all = MagicMock(return_value=rows)
    return result


class TestScimCreateUser:
    async def test_new_account_created_with_membership(self, mock_session: AsyncMock) -> None:
        new_account = _make_account()
        with (
            patch("farna.db.crud.scim.get_account_by_email", AsyncMock(return_value=None)),
            patch("farna.db.crud.scim.get_membership_for_update", AsyncMock()) as get_membership,
            patch("farna.db.crud.scim.create_membership", AsyncMock()) as create_membership,
            patch("farna.db.crud.scim.Account", return_value=new_account) as account_cls,
        ):
            from farna.db.crud.scim import scim_create_user

            result = await scim_create_user(
                mock_session,
                org_id=_ORG_ID,
                email="new@example.com",
                display_name="New User",
            )

        kwargs = account_cls.call_args.kwargs
        assert kwargs["email"] == "new@example.com"
        assert kwargs["auth_provider"] == "scim"
        assert kwargs["password_hash"] is None
        # FAR-3229: a fresh SCIM account is globally active; per-org state is
        # the membership.
        assert kwargs["active"] is True
        create_membership.assert_awaited_once_with(
            mock_session,
            account_id=new_account.id,
            org_id=_ORG_ID,
            role="runner",
        )
        get_membership.assert_not_awaited()
        assert result is new_account

    async def test_new_account_active_false_tombstones_its_membership(self, mock_session: AsyncMock) -> None:
        """FAR-3229: a brand-new inactive SCIM user is a tombstoned membership.

        The account row is created globally active (operator-only ban is never
        SCIM's to write); ``active=False`` on the request is the per-org
        membership tombstone, set on the freshly created membership.
        """
        new_account = _make_account()
        membership = _make_membership()
        with (
            patch("farna.db.crud.scim.get_account_by_email", AsyncMock(return_value=None)),
            patch("farna.db.crud.scim.create_membership", AsyncMock(return_value=membership)),
            patch("farna.db.crud.scim.Account", return_value=new_account),
        ):
            from farna.db.crud.scim import scim_create_user

            result = await scim_create_user(
                mock_session,
                org_id=_ORG_ID,
                email="new@example.com",
                display_name="New User",
                active=False,
            )
        assert membership.deactivated_at is not None
        mock_session.flush.assert_awaited()
        assert result is new_account

    async def test_existing_user_without_membership_gets_one(self, mock_session: AsyncMock) -> None:
        existing = _make_account(password_hash=None)
        with (
            patch("farna.db.crud.scim.get_account_by_email", AsyncMock(return_value=existing)),
            patch("farna.db.crud.scim.get_membership_for_update", AsyncMock(return_value=None)),
            patch("farna.db.crud.scim.create_membership", AsyncMock()) as create_membership,
        ):
            from farna.db.crud.scim import scim_create_user

            result = await scim_create_user(
                mock_session,
                org_id=_ORG_ID,
                email="scim-user@example.com",
                display_name="SCIM User",
                org_role="admin",
            )
        create_membership.assert_awaited_once()
        call_kwargs = create_membership.call_args.kwargs
        assert call_kwargs["org_id"] == _ORG_ID
        assert call_kwargs["role"] == "admin"
        assert result is existing

    async def test_tombstoned_membership_revived(self, mock_session: AsyncMock) -> None:
        deactivated_at = object()
        membership = _make_membership(deactivated_at=deactivated_at)
        existing = _make_account(password_hash="hash-should-clear")
        existing.active = True
        with (
            patch("farna.db.crud.scim.get_account_by_email", AsyncMock(return_value=existing)),
            patch(
                "farna.db.crud.scim.get_membership_for_update",
                AsyncMock(return_value=membership),
            ),
        ):
            from farna.db.crud.scim import scim_create_user

            result = await scim_create_user(
                mock_session,
                org_id=_ORG_ID,
                email="scim-user@example.com",
                display_name="SCIM User",
            )
        assert membership.deactivated_at is None
        assert existing.password_hash is None
        assert result is existing

    async def test_existing_active_membership_idempotent(self, mock_session: AsyncMock) -> None:
        membership = _make_membership()
        existing = _make_account()
        with (
            patch("farna.db.crud.scim.get_account_by_email", AsyncMock(return_value=existing)),
            patch(
                "farna.db.crud.scim.get_membership_for_update",
                AsyncMock(return_value=membership),
            ),
        ):
            from farna.db.crud.scim import scim_create_user

            result = await scim_create_user(
                mock_session,
                org_id=_ORG_ID,
                email="scim-user@example.com",
                display_name="SCIM User",
                org_role="runner",
                active=False,
            )
        assert existing.active is True
        assert result is existing
        # FAR-3229: inactive create is expressed membership-scoped; the global
        # account flag is never written by SCIM.
        assert membership.deactivated_at is not None


class TestScimGetUser:
    async def test_returns_account_when_membership_exists(self, mock_session: AsyncMock) -> None:
        account = _make_account()
        with (
            patch("farna.db.crud.scim.get_account_by_id", AsyncMock(return_value=account)),
            patch(
                "farna.db.crud.scim.get_membership_by_account_and_org",
                AsyncMock(return_value=_make_membership(scim_external_id="idp-get")),
            ),
        ):
            from farna.db.crud.scim import scim_get_user

            result = await scim_get_user(mock_session, _ORG_ID, _ACCOUNT_ID)
        assert result is account
        assert account.scim_external_id == "idp-get"

    async def test_returns_none_when_account_missing(self, mock_session: AsyncMock) -> None:
        with patch("farna.db.crud.scim.get_account_by_id", AsyncMock(return_value=None)):
            from farna.db.crud.scim import scim_get_user

            result = await scim_get_user(mock_session, _ORG_ID, _ACCOUNT_ID)
        assert result is None

    async def test_returns_none_when_no_membership_in_org(self, mock_session: AsyncMock) -> None:
        with (
            patch("farna.db.crud.scim.get_account_by_id", AsyncMock(return_value=_make_account())),
            patch("farna.db.crud.scim.get_membership_by_account_and_org", AsyncMock(return_value=None)),
        ):
            from farna.db.crud.scim import scim_get_user

            result = await scim_get_user(mock_session, _ORG_ID, _ACCOUNT_ID)
        assert result is None

    async def test_scim_deleted_membership_is_absent_by_default(self, mock_session: AsyncMock) -> None:
        """FAR-3549: a SCIM-deleted membership is not an external SCIM resource."""
        with (
            patch("farna.db.crud.scim.get_account_by_id", AsyncMock(return_value=_make_account())),
            patch(
                "farna.db.crud.scim.get_membership_by_account_and_org",
                AsyncMock(return_value=_make_membership(deactivated_at=object(), scim_deleted_at=object())),
            ),
        ):
            from farna.db.crud.scim import scim_get_user

            result = await scim_get_user(mock_session, _ORG_ID, _ACCOUNT_ID)
        assert result is None

    async def test_deactivated_membership_is_visible_by_default(self, mock_session: AsyncMock) -> None:
        """FAR-3549: active=false stays a readable resource; only DELETE hides."""
        account = _make_account()
        membership = _make_membership(deactivated_at=object(), scim_external_id="idp-deactivated")
        with (
            patch("farna.db.crud.scim.get_account_by_id", AsyncMock(return_value=account)),
            patch("farna.db.crud.scim.get_membership_by_account_and_org", AsyncMock(return_value=membership)),
        ):
            from farna.db.crud.scim import scim_get_user

            result = await scim_get_user(mock_session, _ORG_ID, _ACCOUNT_ID)
        assert result is account
        assert account.scim_external_id == "idp-deactivated"
        assert account.scim_membership_deactivated is True
        assert account.scim_membership_scim_deleted is False

    async def test_include_deleted_finds_the_scim_deleted_membership(self, mock_session: AsyncMock) -> None:
        """FAR-3549: DELETE resolves a SCIM-deleted row for an idempotent repeat."""
        account = _make_account()
        membership = _make_membership(scim_deleted_at=object(), scim_external_id="idp-deleted")
        with (
            patch("farna.db.crud.scim.get_account_by_id", AsyncMock(return_value=account)),
            patch("farna.db.crud.scim.get_membership_by_account_and_org", AsyncMock(return_value=membership)),
        ):
            from farna.db.crud.scim import scim_get_user

            result = await scim_get_user(mock_session, _ORG_ID, _ACCOUNT_ID, include_deleted=True)
        assert result is account
        assert account.scim_external_id == "idp-deleted"
        assert account.scim_membership_scim_deleted is True

    async def test_live_only_excludes_a_deactivated_membership(self, mock_session: AsyncMock) -> None:
        """FAR-3549: group member resolution needs a live membership."""
        with (
            patch("farna.db.crud.scim.get_account_by_id", AsyncMock(return_value=_make_account())),
            patch(
                "farna.db.crud.scim.get_membership_by_account_and_org",
                AsyncMock(return_value=_make_membership(deactivated_at=object())),
            ),
        ):
            from farna.db.crud.scim import scim_get_user

            result = await scim_get_user(mock_session, _ORG_ID, _ACCOUNT_ID, live_only=True)
        assert result is None

    async def test_live_membership_marks_the_resource_not_deactivated(self, mock_session: AsyncMock) -> None:
        account = _make_account()
        with (
            patch("farna.db.crud.scim.get_account_by_id", AsyncMock(return_value=account)),
            patch("farna.db.crud.scim.get_membership_by_account_and_org", AsyncMock(return_value=_make_membership())),
        ):
            from farna.db.crud.scim import scim_get_user

            result = await scim_get_user(mock_session, _ORG_ID, _ACCOUNT_ID)
        assert result is account
        assert account.scim_membership_deactivated is False
        assert account.scim_membership_scim_deleted is False


def _active_result(
    account_active: bool = True,
    deactivated_at: object | None = None,
) -> MagicMock:
    result = MagicMock()
    result.first.return_value = (account_active, deactivated_at)
    return result


def _no_active_result() -> MagicMock:
    result = MagicMock()
    result.first.return_value = None
    return result


class TestScimUserActive:
    """FAR-3549: active = global account flag AND live membership (not deleted)."""

    async def test_live_membership_is_active(self, mock_session: AsyncMock) -> None:
        from farna.db.crud.scim import scim_user_active

        mock_session.execute = AsyncMock(return_value=_active_result())
        assert await scim_user_active(mock_session, _ORG_ID, _ACCOUNT_ID) is True

    async def test_tombstoned_membership_is_inactive(self, mock_session: AsyncMock) -> None:
        from farna.db.crud.scim import scim_user_active

        mock_session.execute = AsyncMock(return_value=_active_result(deactivated_at=object()))
        assert await scim_user_active(mock_session, _ORG_ID, _ACCOUNT_ID) is False

    async def test_scim_deleted_membership_is_inactive(self, mock_session: AsyncMock) -> None:
        from farna.db.crud.scim import scim_user_active

        mock_session.execute = AsyncMock(return_value=_active_result(deactivated_at=object()))
        assert await scim_user_active(mock_session, _ORG_ID, _ACCOUNT_ID) is False
        (stmt,) = mock_session.execute.call_args.args
        assert "org_memberships.scim_deleted_at" not in str(stmt)

    async def test_global_ban_makes_a_live_membership_inactive(self, mock_session: AsyncMock) -> None:
        from farna.db.crud.scim import scim_user_active

        mock_session.execute = AsyncMock(return_value=_active_result(account_active=False))
        assert await scim_user_active(mock_session, _ORG_ID, _ACCOUNT_ID) is False

    async def test_missing_membership_is_inactive(self, mock_session: AsyncMock) -> None:
        from farna.db.crud.scim import scim_user_active

        mock_session.execute = AsyncMock(return_value=_no_active_result())
        assert await scim_user_active(mock_session, _ORG_ID, _ACCOUNT_ID) is False

    async def test_reads_with_populate_existing(self, mock_session: AsyncMock) -> None:
        """The membership is re-read with ``populate_existing`` so a raw
        deactivation UPDATE is observed.

        ``deactivate_break_glass`` runs as raw ``text()`` SQL, which bypasses the
        ORM identity map; without the repopulating read the echo reports the
        stale pre-deactivation membership (deactivated_at=None -> active=true).
        """
        from farna.db.crud.scim import scim_user_active

        mock_session.execute = AsyncMock(return_value=_active_result())
        assert await scim_user_active(mock_session, _ORG_ID, _ACCOUNT_ID) is True
        (stmt,) = mock_session.execute.call_args.args
        assert stmt.get_execution_options()["populate_existing"] is True


class TestScimUpdateUser:
    async def test_applies_updates_and_flushes(self, mock_session: AsyncMock) -> None:
        account = _make_account()
        with patch("farna.db.crud.scim.apply_updates") as apply_updates:
            from farna.db.crud.scim import scim_update_user

            result = await scim_update_user(
                mock_session,
                account,
                org_id=_ORG_ID,
                email="changed@example.com",
                display_name="Renamed",
            )
        apply_updates.assert_called_once_with(
            account,
            {"email": "changed@example.com", "display_name": "Renamed"},
        )
        assert result is account
        # FAR-3229: a SCIM update never writes the global accounts.active.
        assert account.active is True

    async def test_org_role_update_executes_membership_statement(self, mock_session: AsyncMock) -> None:
        account = _make_account()
        with patch("farna.db.crud.scim.apply_updates"):
            from farna.db.crud.scim import scim_update_user

            result = await scim_update_user(mock_session, account, org_id=_ORG_ID, org_role="admin")
        assert result is account
        assert mock_session.execute.await_count == 2
        lock_stmt, role_update_stmt = mock_session.execute.await_args_list
        assert lock_stmt.args[0]._for_update_arg is not None
        assert "UPDATE org_memberships" in str(role_update_stmt.args[0])
        assert "role" in str(role_update_stmt.args[0])

    async def test_no_updates_is_noop(self, mock_session: AsyncMock) -> None:
        account = _make_account()
        from farna.db.crud.scim import scim_update_user

        result = await scim_update_user(mock_session, account, org_id=_ORG_ID)
        assert result is account

    async def test_active_true_revives_tombstoned_membership(self, mock_session: AsyncMock) -> None:
        """FAR-3229: PUT/PATCH active=true revives through ``reactivate_membership``.

        The revive clears the tombstone on the SAME identity-mapped membership
        and keeps its current role (the helper is called with ``membership.role``
        rather than a hard-coded or request-supplied role).
        """
        account = _make_account()
        membership = _make_membership(role="admin", deactivated_at=object())
        from farna.db.crud.scim import scim_update_user

        with (
            patch("farna.db.crud.scim.get_membership_for_update", AsyncMock(return_value=membership)),
            patch("farna.db.crud.scim.reactivate_membership", new_callable=AsyncMock) as reactivate,
        ):
            result = await scim_update_user(mock_session, account, org_id=_ORG_ID, active=True)

        reactivate.assert_awaited_once_with(mock_session, membership, "admin")
        assert result is account
        mock_session.flush.assert_awaited_once()
        # FAR-3229: the global operator ban is never written by SCIM.
        assert account.active is True

    async def test_active_true_leaves_a_live_membership_untouched(self, mock_session: AsyncMock) -> None:
        account = _make_account()
        membership = _make_membership()
        from farna.db.crud.scim import scim_update_user

        with (
            patch("farna.db.crud.scim.get_membership_for_update", AsyncMock(return_value=membership)),
            patch("farna.db.crud.scim.reactivate_membership", new_callable=AsyncMock) as reactivate,
        ):
            await scim_update_user(mock_session, account, org_id=_ORG_ID, active=True)

        reactivate.assert_not_awaited()

    async def test_active_true_without_a_membership_fails_loud(self, mock_session: AsyncMock) -> None:
        """A missing membership is unreachable via the routes; fail, do not echo a lie."""
        account = _make_account()
        from farna.db.crud.scim import scim_update_user

        with (
            patch("farna.db.crud.scim.get_membership_for_update", AsyncMock(return_value=None)),
            pytest.raises(ValueError, match="has no membership"),
        ):
            await scim_update_user(mock_session, account, org_id=_ORG_ID, active=True)

    async def test_active_false_is_refused(self, mock_session: AsyncMock) -> None:
        """Deactivation must go through ``scim_deactivate_user``'s guarded path.

        A direct tombstone here would bypass the last-admin guard and the
        credential-family revocation, so the function refuses it loudly.
        """
        account = _make_account()
        from farna.db.crud.scim import scim_update_user

        with pytest.raises(ValueError, match="scim_deactivate_user"):
            await scim_update_user(mock_session, account, org_id=_ORG_ID, active=False)
        mock_session.execute.assert_not_awaited()
        # FAR-3229: the global operator ban is never written by SCIM.
        assert account.active is True


class TestScimDeactivateDelete:
    async def test_deactivate_calls_security_definer_and_refreshes(self, mock_session: AsyncMock) -> None:
        account = _make_account()
        membership = _make_membership(organisation_id=_ORG_ID)
        with (
            patch("farna.db.crud.scim.scim_get_user", AsyncMock(return_value=account)) as get_user,
            patch("farna.db.crud.scim.lock_memberships_for_account", AsyncMock(return_value=[membership])) as lock,
            patch("farna.db.crud.scim.get_membership_for_update") as old_lock,
        ):
            from farna.db.crud.scim import scim_deactivate_user

            result = await scim_deactivate_user(
                mock_session,
                _ORG_ID,
                _ACCOUNT_ID,
                caller_account_id=_ACCOUNT_ID,
            )
        get_user.assert_awaited_once_with(mock_session, _ORG_ID, _ACCOUNT_ID)
        lock.assert_awaited_once_with(mock_session, _ACCOUNT_ID)
        old_lock.assert_not_called()
        # KEYS-05: the IdP deprovisioning seam revokes the account's live keys
        # with the account_decommissioned reason before the definer tombstone.
        key_revoke_stmt = mock_session.execute.call_args_list[0].args[0]
        assert "org_api_keys" in str(key_revoke_stmt)
        executed_stmt, params = mock_session.execute.call_args_list[1].args
        assert params == {"caller": _ACCOUNT_ID, "target": _ACCOUNT_ID}
        assert str(executed_stmt) == "SELECT public.deactivate_break_glass(:caller, :target, false)"
        update_stmt = mock_session.execute.call_args_list[2].args[0]
        assert "scim_deleted_at" in str(update_stmt)
        mock_session.refresh.assert_awaited_once_with(account)
        assert result is account

    async def test_delete_user_returns_false_when_unknown(self, mock_session: AsyncMock) -> None:
        with patch("farna.db.crud.scim.scim_get_user", AsyncMock(return_value=None)):
            from farna.db.crud.scim import scim_delete_user_by_id

            result = await scim_delete_user_by_id(mock_session, _ORG_ID, _ACCOUNT_ID, caller_account_id=_ACCOUNT_ID)
        assert result is False
        mock_session.execute.assert_not_awaited()

    async def test_deactivate_returns_none_when_membership_vanishes_after_lookup(self, mock_session: AsyncMock) -> None:
        account = _make_account()
        with (
            patch("farna.db.crud.scim.scim_get_user", AsyncMock(return_value=account)),
            patch("farna.db.crud.scim.lock_memberships_for_account", AsyncMock(return_value=[])) as lock,
        ):
            from farna.db.crud.scim import scim_deactivate_user

            result = await scim_deactivate_user(mock_session, _ORG_ID, _ACCOUNT_ID, caller_account_id=_ACCOUNT_ID)
        assert result is None
        lock.assert_awaited_once_with(mock_session, _ACCOUNT_ID)
        mock_session.execute.assert_not_awaited()

    async def test_deactivate_returns_none_when_only_another_org_membership_remains(self, mock_session: AsyncMock) -> None:
        account = _make_account()
        other_membership = _make_membership(organisation_id=uuid.uuid4())
        with (
            patch("farna.db.crud.scim.scim_get_user", AsyncMock(return_value=account)),
            patch("farna.db.crud.scim.lock_memberships_for_account", AsyncMock(return_value=[other_membership])) as lock,
        ):
            from farna.db.crud.scim import scim_deactivate_user

            result = await scim_deactivate_user(mock_session, _ORG_ID, _ACCOUNT_ID, caller_account_id=_ACCOUNT_ID)
        assert result is None
        lock.assert_awaited_once_with(mock_session, _ACCOUNT_ID)
        mock_session.execute.assert_not_awaited()

    async def test_delete_returns_false_when_membership_vanishes_after_lookup(self, mock_session: AsyncMock) -> None:
        account = _make_account()
        with (
            patch("farna.db.crud.scim.scim_get_user", AsyncMock(return_value=account)),
            patch("farna.db.crud.scim.lock_memberships_for_account", AsyncMock(return_value=[])) as lock,
        ):
            from farna.db.crud.scim import scim_delete_user_by_id

            result = await scim_delete_user_by_id(mock_session, _ORG_ID, _ACCOUNT_ID, caller_account_id=_ACCOUNT_ID)
        assert result is False
        lock.assert_awaited_once_with(mock_session, _ACCOUNT_ID)
        mock_session.execute.assert_not_awaited()

    async def test_delete_returns_false_when_only_another_org_membership_remains(self, mock_session: AsyncMock) -> None:
        account = _make_account()
        other_membership = _make_membership(organisation_id=uuid.uuid4())
        with (
            patch("farna.db.crud.scim.scim_get_user", AsyncMock(return_value=account)),
            patch("farna.db.crud.scim.lock_memberships_for_account", AsyncMock(return_value=[other_membership])) as lock,
        ):
            from farna.db.crud.scim import scim_delete_user_by_id

            result = await scim_delete_user_by_id(mock_session, _ORG_ID, _ACCOUNT_ID, caller_account_id=_ACCOUNT_ID)
        assert result is False
        lock.assert_awaited_once_with(mock_session, _ACCOUNT_ID)
        mock_session.execute.assert_not_awaited()

    async def test_delete_user_tombstones_and_returns_true(self, mock_session: AsyncMock) -> None:
        membership = _make_membership(organisation_id=_ORG_ID)
        with (
            patch("farna.db.crud.scim.scim_get_user", AsyncMock(return_value=_make_account())) as get_user,
            patch("farna.db.crud.scim.lock_memberships_for_account", AsyncMock(return_value=[membership])) as lock,
        ):
            from farna.db.crud.scim import scim_delete_user_by_id

            result = await scim_delete_user_by_id(mock_session, _ORG_ID, _ACCOUNT_ID, caller_account_id=_ACCOUNT_ID)
        assert result is True
        get_user.assert_awaited_once_with(mock_session, _ORG_ID, _ACCOUNT_ID, include_deleted=True)
        lock.assert_awaited_once_with(mock_session, _ACCOUNT_ID)
        assert mock_session.execute.await_count == 3
        key_revoke_call, deactivate_call, delete_marker_call = mock_session.execute.await_args_list
        assert "org_api_keys" in str(key_revoke_call.args[0])
        assert str(deactivate_call.args[0]) == "SELECT public.deactivate_break_glass(:caller, :target, false)"
        assert "scim_deleted_at" in str(delete_marker_call.args[0])


class TestScimListUsers:
    async def test_lists_users_with_org_scope_and_pagination(self, mock_session: AsyncMock) -> None:
        accounts = [_make_account(), _make_account(email="b@example.com")]
        memberships = [_make_membership(scim_external_id="ext-a"), _make_membership(scim_external_id=None)]
        mock_session.execute = AsyncMock(side_effect=[_count_result(2), _row_listing_result([(accounts[0], memberships[0]), (accounts[1], memberships[1])])])
        from farna.db.crud.scim import scim_list_users

        items, total = await scim_list_users(mock_session, _ORG_ID, start_index=11, count=10)
        assert items == accounts
        assert total == 2
        assert accounts[0].scim_external_id == "ext-a"
        assert accounts[1].scim_external_id is None

    async def test_filter_expression_applied_to_count_and_page(self, mock_session: AsyncMock) -> None:
        """FAR-3219: a parsed filter predicate narrows BOTH the count and the page."""
        accounts = [_make_account(email="alice@example.com")]
        membership = _make_membership(scim_external_id="ext-alice")
        mock_session.execute = AsyncMock(side_effect=[_count_result(1), _row_listing_result([(accounts[0], membership)])])
        from farna.db.crud.scim import scim_list_users
        from farna.db.models.account import Account

        items, total = await scim_list_users(
            mock_session,
            _ORG_ID,
            filter_expression=Account.email == "alice@example.com",
        )
        assert items == accounts
        assert total == 1
        count_stmt, page_stmt = (call.args[0] for call in mock_session.execute.call_args_list)
        assert "accounts.email" in str(count_stmt)
        assert "accounts.email" in str(page_stmt)

    async def test_exclusions_apply_to_both_count_and_page(self, mock_session: AsyncMock) -> None:
        """FAR-3228/FAR-3549: SCIM-delete/service/break-glass exclusions are in the SQL predicate.

        Both the count query and the page query must carry the same visible-set
        exclusions BEFORE OFFSET/LIMIT, so totals are exact and paging cannot be
        underfilled by post-paging filtering. A membership is SCIM-deleted only
        when both lifecycle markers are set.
        """
        mock_session.execute = AsyncMock(side_effect=[_count_result(0), _row_listing_result([])])
        from farna.db.crud.scim import scim_list_users

        await scim_list_users(mock_session, _ORG_ID, start_index=1, count=2)
        count_stmt, page_stmt = (call.args[0] for call in mock_session.execute.call_args_list)
        for stmt in (count_stmt, page_stmt):
            sql = str(stmt)
            assert "org_memberships.scim_deleted_at IS NULL" in sql
            assert "org_memberships.deactivated_at IS NULL" in sql
            assert "accounts.kind" in sql
            assert "accounts.is_break_glass" in sql
        page_sql = str(page_stmt)
        assert "ORDER BY accounts.created_at, accounts.id" in page_sql
        assert "LIMIT" in page_sql

    async def test_programming_error_propagates(self, mock_session: AsyncMock, caplog: pytest.LogCaptureFixture) -> None:
        """FAR-3244: a missing migration must NOT look like an empty collection."""
        mock_session.execute = AsyncMock(side_effect=ProgrammingError("42P01", None, Exception("boom")))
        from farna.db.crud.scim import scim_list_users

        with caplog.at_level("WARNING", logger="farna.db.crud.scim"), pytest.raises(ProgrammingError):
            await scim_list_users(mock_session, _ORG_ID)
        assert "SCIM list_users: schema not migrated" in caplog.text


class TestScimGroupOperations:
    async def test_create_group_without_account_uses_nil_uuid(self, mock_session: AsyncMock) -> None:
        team = _make_team()
        with patch("farna.db.crud.scim.create_team", AsyncMock(return_value=team)) as create_team:
            from farna.db.crud.scim import scim_create_group

            result = await scim_create_group(
                mock_session,
                org_id=_ORG_ID,
                display_name="Idps",
                description="desc",
            )
        create_team.assert_awaited_once_with(
            mock_session,
            org_id=_ORG_ID,
            name="Idps",
            account_id=uuid.UUID(int=0),
            description="desc",
        )
        assert result is team

    async def test_create_group_with_account(self, mock_session: AsyncMock) -> None:
        team = _make_team()
        with (
            patch("farna.db.crud.scim.create_team", AsyncMock(return_value=team)) as create_team,
        ):
            from farna.db.crud.scim import scim_create_group

            result = await scim_create_group(
                mock_session,
                org_id=_ORG_ID,
                display_name="Idps",
                account_id=_ACCOUNT_ID,
            )
        assert create_team.call_args.kwargs["account_id"] == _ACCOUNT_ID
        assert result is team

    async def test_get_and_delete_group_delegate(self, mock_session: AsyncMock) -> None:
        team = _make_team()
        with (
            patch("farna.db.crud.scim.get_team", AsyncMock(return_value=team)) as get_team,
            patch("farna.db.crud.scim.delete_team", AsyncMock(return_value=True)) as delete_team,
        ):
            from farna.db.crud.scim import scim_delete_group_by_id, scim_get_group

            assert await scim_get_group(mock_session, _TEAM_ID) is team
            assert await scim_delete_group_by_id(mock_session, _TEAM_ID) is True
        get_team.assert_awaited_once_with(mock_session, _TEAM_ID)
        delete_team.assert_awaited_once_with(mock_session, _TEAM_ID)

    async def test_update_group_no_updates_returns_team(self, mock_session: AsyncMock) -> None:
        team = _make_team()
        from farna.db.crud.scim import scim_update_group

        assert await scim_update_group(mock_session, team) is team

    async def test_update_group_renames(self, mock_session: AsyncMock) -> None:
        team = _make_team()
        renamed = _make_team(name="Renamed")
        with (
            patch("farna.db.crud.scim.update_team", AsyncMock(return_value=renamed)) as update_team,
        ):
            from farna.db.crud.scim import scim_update_group

            result = await scim_update_group(mock_session, team, name="Renamed")
        update_team.assert_awaited_once_with(mock_session, team.id, {"name": "Renamed", "scim_managed": True})
        mock_session.refresh.assert_awaited_once_with(renamed)
        assert result is renamed

    async def test_update_group_missing_returns_none_without_refresh(self, mock_session: AsyncMock) -> None:
        team = _make_team()
        with patch("farna.db.crud.scim.update_team", AsyncMock(return_value=None)):
            from farna.db.crud.scim import scim_update_group

            result = await scim_update_group(mock_session, team, external_id="grp-ext")
        assert result is None
        mock_session.refresh.assert_not_awaited()

    async def test_list_groups(self, mock_session: AsyncMock) -> None:
        teams = [_make_team(), _make_team(name="B Team")]
        mock_session.execute = AsyncMock(side_effect=[_count_result(2), _listing_result(teams)])
        from farna.db.crud.scim import scim_list_groups
        from farna.db.models.team import Team

        items, total = await scim_list_groups(
            mock_session,
            _ORG_ID,
            filter_expression=Team.name == "B Team",
            count=5,
        )
        assert items == teams
        assert total == 2
        count_stmt, page_stmt = (call.args[0] for call in mock_session.execute.call_args_list)
        assert "teams.name" in str(count_stmt)
        assert "teams.name" in str(page_stmt)

    async def test_list_groups_programming_error(self, mock_session: AsyncMock, caplog: pytest.LogCaptureFixture) -> None:
        """FAR-3244: a missing migration propagates (routes map it to 501)."""
        mock_session.execute = AsyncMock(side_effect=ProgrammingError("42P01", None, Exception("boom")))
        from farna.db.crud.scim import scim_list_groups

        with caplog.at_level("WARNING", logger="farna.db.crud.scim"), pytest.raises(ProgrammingError):
            await scim_list_groups(mock_session, _ORG_ID)
        assert "SCIM list_groups: schema not migrated" in caplog.text


class TestScimGroupMembership:
    async def test_add_member_reuses_existing_membership(self, mock_session: AsyncMock) -> None:
        existing = _make_membership()
        with (
            patch(
                "farna.db.crud.scim.get_membership_by_team_and_account",
                AsyncMock(return_value=existing),
            ),
            patch("farna.db.crud.scim.add_team_member") as add_team_member,
        ):
            from farna.db.crud.scim import scim_add_group_member

            result = await scim_add_group_member(mock_session, org_id=_ORG_ID, team_id=_TEAM_ID, user_id=_ACCOUNT_ID)
        add_team_member.assert_not_awaited()
        assert result is existing

    async def test_add_member_creates_membership(self, mock_session: AsyncMock) -> None:
        created = _make_membership(role="viewer")
        with (
            patch(
                "farna.db.crud.scim.get_membership_by_team_and_account",
                AsyncMock(return_value=None),
            ),
            patch("farna.db.crud.scim.add_team_member", AsyncMock(return_value=created)) as add_team_member,
        ):
            from farna.db.crud.scim import scim_add_group_member

            result = await scim_add_group_member(mock_session, org_id=_ORG_ID, team_id=_TEAM_ID, user_id=_ACCOUNT_ID)
        add_team_member.assert_awaited_once_with(
            mock_session,
            org_id=_ORG_ID,
            team_id=_TEAM_ID,
            account_id=_ACCOUNT_ID,
            role="viewer",
        )
        # FAR-3230: the role written must be one ck_team_memberships_role accepts.
        assert add_team_member.await_args.kwargs["role"] in _DB_VALID_TEAM_ROLES
        assert result is created

    async def test_remove_member_missing_returns_false(self, mock_session: AsyncMock) -> None:
        with (
            patch(
                "farna.db.crud.scim.get_membership_by_team_and_account",
                AsyncMock(return_value=None),
            ),
        ):
            from farna.db.crud.scim import scim_remove_group_member

            result = await scim_remove_group_member(mock_session, _TEAM_ID, _ACCOUNT_ID)
        assert result is False

    async def test_remove_member_removes_by_membership_id(self, mock_session: AsyncMock) -> None:
        membership = _make_membership()
        with (
            patch(
                "farna.db.crud.scim.get_membership_by_team_and_account",
                AsyncMock(return_value=membership),
            ),
            patch("farna.db.crud.scim.remove_team_member", AsyncMock()) as remove_team_member,
        ):
            from farna.db.crud.scim import scim_remove_group_member

            result = await scim_remove_group_member(mock_session, _TEAM_ID, _ACCOUNT_ID)
        remove_team_member.assert_awaited_once_with(mock_session, membership.id)
        assert result is True

    async def test_list_group_members(self, mock_session: AsyncMock) -> None:
        members = [_make_membership(), _make_membership(account_id=uuid.uuid4())]
        mock_session.execute = AsyncMock(return_value=_listing_result(members))
        from farna.db.crud.scim import scim_list_group_members

        result = await scim_list_group_members(mock_session, _TEAM_ID)
        assert result == members


class TestScimBreakGlassRefusal:
    """FAR-3231: the data-layer second line of defence.

    Every user-mutation CRUD entry point refuses a break-glass target BEFORE it
    can reach the destructive ``deactivate_break_glass`` break-glass branch. The
    refusal logs and raises ``ScimBreakGlassRefusedError``; the account row is never
    mutated.
    """

    async def test_update_refuses_and_leaves_the_row_untouched(self, mock_session: AsyncMock, caplog: pytest.LogCaptureFixture) -> None:
        account = _make_account(is_break_glass=True)
        from farna.db.crud.scim import ScimBreakGlassRefusedError, scim_update_user

        with caplog.at_level("WARNING", logger="farna.db.crud.scim"), pytest.raises(ScimBreakGlassRefusedError):
            await scim_update_user(mock_session, account, org_id=_ORG_ID, email="attacker@example.com", display_name="X")
        assert "break-glass account is not SCIM-addressable" in caplog.text
        assert account.email == "scim-user@example.com"
        assert account.display_name == "SCIM User"
        mock_session.flush.assert_not_awaited()

    async def test_deactivate_refuses_before_the_security_definer(self, mock_session: AsyncMock) -> None:
        account = _make_account(is_break_glass=True)
        from farna.db.crud.scim import ScimBreakGlassRefusedError, scim_deactivate_user

        with patch("farna.db.crud.scim.scim_get_user", AsyncMock(return_value=account)), pytest.raises(ScimBreakGlassRefusedError):
            await scim_deactivate_user(mock_session, _ORG_ID, _ACCOUNT_ID, caller_account_id=_ACCOUNT_ID)
        mock_session.execute.assert_not_awaited()

    async def test_delete_refuses_before_the_security_definer(self, mock_session: AsyncMock) -> None:
        account = _make_account(is_break_glass=True)
        from farna.db.crud.scim import ScimBreakGlassRefusedError, scim_delete_user_by_id

        with patch("farna.db.crud.scim.scim_get_user", AsyncMock(return_value=account)), pytest.raises(ScimBreakGlassRefusedError):
            await scim_delete_user_by_id(mock_session, _ORG_ID, _ACCOUNT_ID, caller_account_id=_ACCOUNT_ID)
        mock_session.execute.assert_not_awaited()

    async def test_create_refuses_a_break_glass_email_collision(self, mock_session: AsyncMock) -> None:
        existing = _make_account(is_break_glass=True)
        from farna.db.crud.scim import ScimBreakGlassRefusedError, scim_create_user

        with patch("farna.db.crud.scim.get_account_by_email", AsyncMock(return_value=existing)), pytest.raises(ScimBreakGlassRefusedError):
            await scim_create_user(mock_session, org_id=_ORG_ID, email="bg@example.com", display_name="BG")
        # No tombstone clear, no password reset, no active write.
        assert existing.password_hash == "old-hash"
        assert existing.active is True


class TestScimNeverWritesGlobalActive:
    """FAR-3229: an operator ban (``accounts.active=False``) survives SCIM."""

    async def test_update_does_not_reactivate_a_banned_account(self, mock_session: AsyncMock) -> None:
        banned = _make_account(active=False)
        membership = _make_membership()
        from farna.db.crud.scim import scim_update_user

        with (
            patch("farna.db.crud.scim.get_membership_for_update", AsyncMock(return_value=membership)),
            patch("farna.db.crud.scim.apply_updates") as apply_updates,
        ):
            await scim_update_user(mock_session, banned, org_id=_ORG_ID, email="new@example.com", active=True)
        _args, updates = apply_updates.call_args.args
        assert "active" not in updates
        assert banned.active is False

    async def test_create_existing_account_never_lifts_a_ban(self, mock_session: AsyncMock) -> None:
        banned = _make_account(active=False, password_hash=None)
        membership = _make_membership()
        from farna.db.crud.scim import scim_create_user

        with (
            patch("farna.db.crud.scim.get_account_by_email", AsyncMock(return_value=banned)),
            patch("farna.db.crud.scim.get_membership_for_update", AsyncMock(return_value=membership)),
        ):
            await scim_create_user(mock_session, org_id=_ORG_ID, email="scim-user@example.com", display_name="SCIM User", active=True)
        assert banned.active is False
        assert membership.deactivated_at is None


class TestScimAgainstARealSession:
    """A REAL session (SQLite) proves the account row keeps its global state.

    The Postgres-only deactivation path (``deactivate_break_glass``) cannot run
    on SQLite, so the create/update arms are exercised here and the DELETE /
    PUT/PATCH-active=false arms are covered by the mock tests above plus the
    real-Postgres integration suite (deferred in this worktree).
    """

    @pytest.fixture
    async def real_session(self, tmp_path: Any):
        from sqlalchemy import ARRAY
        from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

        import farna.db.models  # noqa: F401 - registers the metadata
        from farna.db.models.base import Base

        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'scim-crud.db'}")
        tables = [t for t in Base.metadata.sorted_tables if not any(isinstance(c.type, ARRAY) for c in t.columns)]
        async with engine.begin() as conn:
            await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=tables))
        async with AsyncSession(engine) as session:
            yield session
        await engine.dispose()

    async def test_create_and_update_leave_a_banned_account_inactive(self, real_session: AsyncSession) -> None:
        from farna.db.crud.org_membership import create_membership
        from farna.db.crud.scim import scim_create_user, scim_update_user
        from farna.db.models.account import Account
        from farna.db.models.organisation import Organisation

        org_id = uuid.uuid4()
        banned_id = uuid.uuid4()
        band = Organisation(id=org_id, name="SCIM Org", slug="scim-org")
        # Set the boolean flag explicitly: SQLite renders the model's string
        # server_default as text, which a Boolean read coerces to True. In
        # PostgreSQL the server default is a real boolean FALSE.
        banned = Account(id=banned_id, email="banned@example.com", display_name="Banned", active=False, is_break_glass=False, is_system_admin=False)
        real_session.add_all([band, banned])
        await real_session.flush()
        await create_membership(real_session, account_id=banned_id, org_id=org_id)
        await real_session.flush()

        await scim_create_user(
            real_session,
            org_id=org_id,
            email="banned@example.com",
            display_name="Banned",
            active=True,
        )
        await real_session.refresh(banned)
        assert banned.active is False

        await scim_update_user(
            real_session,
            banned,
            org_id=org_id,
            email="banned@example.com",
            display_name="Renamed",
            active=True,
        )
        await real_session.refresh(banned)
        assert banned.active is False
        assert banned.display_name == "Renamed"

    async def test_active_map_reports_membership_state_in_one_query(self, real_session: AsyncSession) -> None:
        """FAR-3228: the bulk active map reflects membership tombstones, not the global flag.

        Exercises ``scim_user_active_map`` against a real session: a live
        membership maps to ``True``, a tombstoned one to ``False``, and an
        account with no membership is absent (treated as inactive). The
        account-global ``accounts.active`` flag stays ``True`` for the
        tombstoned account, so the map's ``False`` can only come from the
        membership state — which is exactly what the list must report.
        """
        from datetime import UTC, datetime

        from farna.db.crud.org_membership import create_membership
        from farna.db.crud.scim import scim_user_active_map
        from farna.db.models.account import Account
        from farna.db.models.organisation import Organisation

        org_id = uuid.uuid4()
        live_id = uuid.uuid4()
        suspended_id = uuid.uuid4()
        unprovisioned_id = uuid.uuid4()
        org = Organisation(id=org_id, name="SCIM Map Org", slug="scim-map-org")
        live = Account(id=live_id, email="live@example.com", display_name="Live", active=True, is_break_glass=False, is_system_admin=False)
        suspended = Account(id=suspended_id, email="suspended@example.com", display_name="Suspended", active=True, is_break_glass=False, is_system_admin=False)
        real_session.add_all([org, live, suspended])
        await real_session.flush()
        await create_membership(real_session, account_id=live_id, org_id=org_id)
        suspended_membership = await create_membership(real_session, account_id=suspended_id, org_id=org_id)
        suspended_membership.deactivated_at = datetime(2025, 1, 1, tzinfo=UTC)
        await real_session.flush()

        active_map = await scim_user_active_map(real_session, org_id, [live_id, suspended_id, unprovisioned_id])

        assert active_map[live_id] is True
        assert active_map[suspended_id] is False
        assert unprovisioned_id not in active_map
        assert not await scim_user_active_map(real_session, org_id, [])

    async def test_update_active_true_revives_a_tombstoned_membership(self, real_session: AsyncSession) -> None:
        """FAR-3229: a real session proves PUT/PATCH active=true revives the membership.

        A tombstoned membership is re-enabled by ``scim_update_user(active=True)``:
        the tombstone is cleared in the database, and ``scim_user_active`` then
        reports ``True``. The account-global flag never changes.
        """
        from datetime import UTC, datetime

        from farna.db.crud.org_membership import create_membership
        from farna.db.crud.scim import scim_update_user, scim_user_active
        from farna.db.models.account import Account
        from farna.db.models.organisation import Organisation

        org_id = uuid.uuid4()
        account_id = uuid.uuid4()
        org = Organisation(id=org_id, name="SCIM Revive Org", slug="scim-revive-org")
        suspended = Account(id=account_id, email="suspended@example.com", display_name="Suspended", active=True, is_break_glass=False, is_system_admin=False)
        real_session.add_all([org, suspended])
        await real_session.flush()
        membership = await create_membership(real_session, account_id=account_id, org_id=org_id, role="admin")
        membership.deactivated_at = datetime(2025, 1, 1, tzinfo=UTC)
        await real_session.flush()
        assert await scim_user_active(real_session, org_id, account_id) is False

        await scim_update_user(real_session, suspended, org_id=org_id, active=True)

        await real_session.refresh(membership)
        assert membership.deactivated_at is None
        # The revive preserves the existing role — it re-enables, it does not re-role.
        assert membership.role == "admin"
        assert await scim_user_active(real_session, org_id, account_id) is True

    async def test_scim_user_active_reads_past_a_stale_identity_map(self, real_session: AsyncSession) -> None:
        """FAR-3229 finding #2: the active echo must not read a stale membership.

        A deactivation runs ``deactivate_break_glass`` as raw ``text()`` SQL,
        which does not notify the ORM identity map. Reproduce that here: load the
        membership (deactivated_at=None), mutate it with a raw UPDATE, then ask
        ``scim_user_active`` — the ``populate_existing`` read must observe the
        new tombstone and return ``False``. Without it the identity-mapped
        object still reads ``True`` and a PUT/PATCH active=false echo lies.
        """
        from sqlalchemy import text

        from farna.db.crud.org_membership import create_membership, get_membership_by_account_and_org
        from farna.db.crud.scim import scim_user_active
        from farna.db.models.account import Account
        from farna.db.models.organisation import Organisation

        org_id = uuid.uuid4()
        account_id = uuid.uuid4()
        org = Organisation(id=org_id, name="SCIM Stale Org", slug="scim-stale-org")
        account = Account(id=account_id, email="stale@example.com", display_name="Stale", active=True, is_break_glass=False, is_system_admin=False)
        real_session.add_all([org, account])
        await real_session.flush()
        await create_membership(real_session, account_id=account_id, org_id=org_id)
        await real_session.flush()

        # Load the membership into the identity map, mirroring the request-start
        # scim_get_user lookup.
        loaded = await get_membership_by_account_and_org(real_session, account_id, org_id)
        assert loaded is not None
        assert loaded.deactivated_at is None

        # Simulate the SECURITY DEFINER raw-SQL tombstone (identity-map blind).
        await real_session.execute(
            text("UPDATE org_memberships SET deactivated_at = CURRENT_TIMESTAMP WHERE account_id = :account_id AND organisation_id = :org_id"),
            {"account_id": account_id.hex, "org_id": org_id.hex},
        )

        assert await scim_user_active(real_session, org_id, account_id) is False

    async def test_scim_user_active_map_reads_past_a_stale_identity_map(self, real_session: AsyncSession) -> None:
        """FAR-3229 finding #2: the bulk active map must not read stale state either.

        The map is a column projection, but it carries ``populate_existing`` so
        a future widening to entity loading cannot reintroduce the stale
        identity-map read. Prove the behaviour: load the membership, tombstone
        it with raw SQL, and assert the map reports ``False``.
        """
        from sqlalchemy import text

        from farna.db.crud.org_membership import create_membership, get_membership_by_account_and_org
        from farna.db.crud.scim import scim_user_active_map
        from farna.db.models.account import Account
        from farna.db.models.organisation import Organisation

        org_id = uuid.uuid4()
        account_id = uuid.uuid4()
        org = Organisation(id=org_id, name="SCIM Map Stale Org", slug="scim-map-stale-org")
        account = Account(id=account_id, email="map-stale@example.com", display_name="Map Stale", active=True, is_break_glass=False, is_system_admin=False)
        real_session.add_all([org, account])
        await real_session.flush()
        await create_membership(real_session, account_id=account_id, org_id=org_id)
        await real_session.flush()

        loaded = await get_membership_by_account_and_org(real_session, account_id, org_id)
        assert loaded is not None
        assert loaded.deactivated_at is None

        await real_session.execute(
            text("UPDATE org_memberships SET deactivated_at = CURRENT_TIMESTAMP WHERE account_id = :account_id AND organisation_id = :org_id"),
            {"account_id": account_id.hex, "org_id": org_id.hex},
        )

        active_map = await scim_user_active_map(real_session, org_id, [account_id])
        assert active_map[account_id] is False

    async def test_add_group_member_writes_a_db_valid_role(self, real_session: AsyncSession) -> None:
        """FAR-3230: a real session proves a group-member add writes ``viewer``.

        ``scim_add_group_member`` defaulted to ``"member"``, which
        ``ck_team_memberships_role`` rejects (viewer | runner | operator), so
        every SCIM group-member add failed on Postgres with an IntegrityError the
        route mapped to 409. The real-Postgres conformance suite (FAR-3236)
        carries the end-to-end proof; here the same CHECK constraint runs on
        SQLite, so a regression fails without a database server.
        """
        from sqlalchemy.exc import IntegrityError

        from farna.db.crud.scim import scim_add_group_member
        from farna.db.crud.team_membership import add_team_member
        from farna.db.models.account import Account
        from farna.db.models.organisation import Organisation
        from farna.db.models.team import Team

        org_id = uuid.uuid4()
        owner_id = uuid.uuid4()
        member_id = uuid.uuid4()
        other_member_id = uuid.uuid4()
        team_id = uuid.uuid4()
        org = Organisation(id=org_id, name="SCIM Group Org", slug="scim-group-org")
        owner = Account(id=owner_id, email="owner@example.com", display_name="Owner", active=True, is_break_glass=False, is_system_admin=False)
        member = Account(id=member_id, email="member@example.com", display_name="Member", active=True, is_break_glass=False, is_system_admin=False)
        other_member = Account(id=other_member_id, email="other@example.com", display_name="Other", active=True, is_break_glass=False, is_system_admin=False)
        team = Team(id=team_id, organisation_id=org_id, name="Engineering", account_id=owner_id)
        real_session.add_all([org, owner, member, other_member, team])
        await real_session.flush()

        membership = await scim_add_group_member(real_session, org_id=org_id, team_id=team_id, user_id=member_id)

        assert membership.role == "viewer"
        assert membership.role in _DB_VALID_TEAM_ROLES

        # The constraint is what failed on Postgres — prove it is live here too,
        # so this test cannot pass against a schema that dropped the CHECK.
        with pytest.raises(IntegrityError):
            await add_team_member(real_session, org_id=org_id, team_id=team_id, account_id=other_member_id, role="member")
        await real_session.rollback()


class TestScimExternalIdCrud:
    """FAR-3226: externalId lookup, bulk projection and persistence helpers."""

    async def test_create_user_persists_new_membership_external_id(self, mock_session: AsyncMock) -> None:
        new_account = _make_account()
        membership = _make_membership()
        with (
            patch("farna.db.crud.scim.get_account_by_email", AsyncMock(return_value=None)),
            patch("farna.db.crud.scim.create_membership", AsyncMock(return_value=membership)),
            patch("farna.db.crud.scim.Account", return_value=new_account),
        ):
            from farna.db.crud.scim import scim_create_user

            await scim_create_user(
                mock_session,
                org_id=_ORG_ID,
                email="new@example.com",
                display_name="New User",
                external_id="idp-new",
            )
        assert membership.scim_external_id == "idp-new"

    async def test_create_user_updates_existing_membership_external_id(self, mock_session: AsyncMock) -> None:
        existing = _make_account()
        membership = _make_membership()
        with (
            patch("farna.db.crud.scim.get_account_by_email", AsyncMock(return_value=existing)),
            patch("farna.db.crud.scim.get_membership_for_update", AsyncMock(return_value=membership)),
        ):
            from farna.db.crud.scim import scim_create_user

            await scim_create_user(
                mock_session,
                org_id=_ORG_ID,
                email="scim-user@example.com",
                display_name="SCIM User",
                external_id="idp-updated",
            )
        assert membership.scim_external_id == "idp-updated"

    async def test_revive_tombstoned_user_updates_identity_and_preserves_role(self, mock_session: AsyncMock) -> None:
        account = _make_account(email="old@example.com", display_name="Old Name", password_hash="old-hash")
        membership = _make_membership(
            role="operator",
            deactivated_at=object(),
            scim_deleted_at=object(),
            scim_external_id="idp-revive",
        )
        with patch("farna.db.crud.scim.get_membership_for_update", AsyncMock(return_value=membership)):
            from farna.db.crud.scim import scim_revive_user

            result = await scim_revive_user(
                mock_session,
                account,
                org_id=_ORG_ID,
                email="new@example.com",
                display_name="New Name",
                active=True,
                external_id="idp-revive",
            )
        assert result is account
        assert account.email == "new@example.com"
        assert account.display_name == "New Name"
        assert account.password_hash is None
        assert account.active is True
        assert membership.deactivated_at is None
        assert membership.scim_deleted_at is None
        assert membership.role == "operator"
        assert membership.scim_external_id == "idp-revive"
        mock_session.flush.assert_awaited_once()
        mock_session.refresh.assert_awaited_once_with(account)

    async def test_revive_inactive_user_keeps_membership_tombstoned(self, mock_session: AsyncMock) -> None:
        account = _make_account()
        membership = _make_membership(
            deactivated_at=object(),
            scim_deleted_at=object(),
            scim_external_id="idp-revive",
        )
        with patch("farna.db.crud.scim.get_membership_for_update", AsyncMock(return_value=membership)):
            from farna.db.crud.scim import scim_revive_user

            await scim_revive_user(
                mock_session,
                account,
                org_id=_ORG_ID,
                email="new@example.com",
                display_name="New Name",
                active=False,
                external_id="idp-revive",
            )
        assert membership.deactivated_at is not None
        assert membership.scim_deleted_at is None

    async def test_revive_without_membership_fails_loud(self, mock_session: AsyncMock) -> None:
        from farna.db.crud.scim import scim_revive_user

        account = _make_account()
        with (
            patch("farna.db.crud.scim.get_membership_for_update", AsyncMock(return_value=None)),
            pytest.raises(ValueError, match="has no membership"),
        ):
            await scim_revive_user(
                mock_session,
                account,
                org_id=_ORG_ID,
                email="new@example.com",
                display_name="New Name",
                external_id="idp-revive",
            )

    async def test_get_user_by_external_id_returns_matching_account(self, mock_session: AsyncMock) -> None:
        account = _make_account()
        membership = _make_membership(scim_external_id="idp-lookup")
        result = MagicMock()
        result.first.return_value = (account, membership)
        mock_session.execute = AsyncMock(return_value=result)
        from farna.db.crud.scim import scim_get_user_by_external_id

        found = await scim_get_user_by_external_id(mock_session, _ORG_ID, "idp-lookup")
        assert found is account
        assert account.scim_membership_scim_deleted is False

    async def test_get_user_by_external_id_returns_none_when_absent(self, mock_session: AsyncMock) -> None:
        result = MagicMock()
        result.first.return_value = None
        mock_session.execute = AsyncMock(return_value=result)
        from farna.db.crud.scim import scim_get_user_by_external_id

        found = await scim_get_user_by_external_id(mock_session, _ORG_ID, "missing-external-id")
        assert found is None

    def test_membership_is_scim_deleted_only_with_both_markers(self) -> None:
        from farna.db.crud.scim import scim_membership_is_deleted

        assert scim_membership_is_deleted(_make_membership(deactivated_at=object(), scim_deleted_at=object())) is True
        assert scim_membership_is_deleted(_make_membership(deactivated_at=object())) is False
        assert scim_membership_is_deleted(_make_membership(scim_deleted_at=object())) is False
        assert scim_membership_is_deleted(_make_membership()) is False

    async def test_set_user_external_id_updates_and_flushes(self, mock_session: AsyncMock) -> None:
        from farna.db.crud.scim import scim_set_user_external_id

        await scim_set_user_external_id(mock_session, org_id=_ORG_ID, account_id=_ACCOUNT_ID, external_id="idp-set")

        mock_session.execute.assert_awaited_once()
        mock_session.flush.assert_awaited_once()

    async def test_set_user_external_id_skips_when_membership_vanishes(self, mock_session: AsyncMock) -> None:
        from farna.db.crud.scim import scim_set_user_external_id

        with patch("farna.db.crud.scim.get_membership_for_update", AsyncMock(return_value=None)):
            await scim_set_user_external_id(mock_session, org_id=_ORG_ID, account_id=_ACCOUNT_ID, external_id="idp-set")

        mock_session.execute.assert_not_awaited()
        mock_session.flush.assert_not_awaited()

    async def test_mark_user_managed_skips_when_membership_vanishes(self, mock_session: AsyncMock) -> None:
        from farna.db.crud.scim import scim_mark_user_managed

        with patch("farna.db.crud.scim.get_membership_for_update", AsyncMock(return_value=None)):
            await scim_mark_user_managed(mock_session, org_id=_ORG_ID, account_id=_ACCOUNT_ID)

        mock_session.execute.assert_not_awaited()
        mock_session.flush.assert_not_awaited()

    async def test_get_group_by_external_id_returns_team(self, mock_session: AsyncMock) -> None:
        team = _make_team()
        result = MagicMock()
        result.scalar_one_or_none.return_value = team
        mock_session.execute = AsyncMock(return_value=result)
        from farna.db.crud.scim import scim_get_group_by_external_id

        assert await scim_get_group_by_external_id(mock_session, _ORG_ID, "grp-ext") is team

    async def test_create_group_persists_external_id(self, mock_session: AsyncMock) -> None:
        team = _make_team()
        with patch("farna.db.crud.scim.create_team", AsyncMock(return_value=team)):
            from farna.db.crud.scim import scim_create_group

            result = await scim_create_group(
                mock_session,
                org_id=_ORG_ID,
                display_name="Idps",
                external_id="grp-ext",
            )
        assert result is team
        assert team.scim_external_id == "grp-ext"
        mock_session.refresh.assert_awaited_once_with(team)

    async def test_update_group_sets_and_clears_external_id(self, mock_session: AsyncMock) -> None:
        team = _make_team()
        updated = _make_team()
        with patch("farna.db.crud.scim.update_team", AsyncMock(return_value=updated)) as update_team:
            from farna.db.crud.scim import scim_update_group

            result = await scim_update_group(mock_session, team, external_id="grp-new")
            assert result is updated
            update_team.assert_awaited_once_with(mock_session, team.id, {"scim_external_id": "grp-new", "scim_managed": True})

            update_team.reset_mock()
            result = await scim_update_group(mock_session, team, external_id=None)
            assert result is updated
            update_team.assert_awaited_once_with(mock_session, team.id, {"scim_external_id": None, "scim_managed": True})
