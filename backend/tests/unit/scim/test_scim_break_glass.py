"""FAR-3231: break-glass accounts are not SCIM-addressable.

SCIM DELETE / PUT active=false / PATCH active=false reach
``deactivate_break_glass``, whose break-glass branch nulls the expiry, stamps
``break_glass_deactivated_at`` and re-randomises the password. The admin API
forbids that on every path; SCIM must too, and it answers a break-glass id as
a 404 exactly like an unknown id so a provisioning client cannot enumerate it.
"""

from collections.abc import Callable, Generator
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError

from farna.api.routes import scim as scim_routes
from tests.unit.scim.helpers import AUTH_HEADERS, PATCH_USER_BODY, TEAM_ID, USER_CREATE_BODY, USER_ID, assert_scim_error, make_team, make_user

_BREAK_GLASS = make_user(is_break_glass=True)


@pytest.fixture(autouse=True)
def scim_feature_enabled() -> Generator[None, None, None]:
    from farna.api.main import app
    from farna.auth.scim_auth import get_scim_plan_context
    from farna.core.feature_flags import DbPlanContext, FeatureFlagRegistry

    app.dependency_overrides[get_scim_plan_context] = lambda: DbPlanContext(FeatureFlagRegistry(current_tier="team"))
    yield
    app.dependency_overrides.pop(get_scim_plan_context, None)


def _refuse_status(exc: pytest.ExceptionInfo[HTTPException]) -> int:
    return exc.value.status_code


def _without_request_id(body: dict[str, object]) -> dict[str, object]:
    """The response body minus its per-request correlation id.

    ``request_id`` is unique per request by design and carries no signal about
    the collision, so it is excluded from the equality comparison.
    """
    return {key: value for key, value in body.items() if key != "request_id"}


def test_require_human_scim_user_rejects_break_glass() -> None:
    with pytest.raises(HTTPException) as exc_info:
        scim_routes._require_human_scim_user(_BREAK_GLASS, USER_ID)
    assert _refuse_status(exc_info) == 404


class TestBreakGlassReads:
    def test_get_returns_404_like_an_unknown_id(self, scim_client: Callable[..., TestClient]) -> None:
        client = scim_client()
        with (
            patch("farna.api.routes.scim.scim_get_user", return_value=_BREAK_GLASS),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.get(f"/scim/v2/Users/{USER_ID}", headers=AUTH_HEADERS)
        assert resp.status_code == 404

    def test_list_reports_the_query_live_set_and_count_truthfully(self, scim_client: Callable[..., TestClient]) -> None:
        """FAR-3228: the route no longer post-filters the page or rewrites the count.

        Break-glass exclusion is applied in ``scim_list_users``' SQL predicate
        (both the count and the page), so the route reports the live set it is
        given. The end-to-end exclusion is proven against real SQL in
        ``tests/integration/scim/test_scim_postgres_conformance.py`` and the
        real-session lifecycle suite.
        """
        client = scim_client()
        human = make_user(id=USER_ID)
        with (
            patch("farna.api.routes.scim.scim_list_users", return_value=([human], 1)),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.get("/scim/v2/Users", headers=AUTH_HEADERS)
        assert resp.status_code == 200
        body = resp.json()
        assert body["totalResults"] == 1
        assert body["itemsPerPage"] == 1
        assert [r["id"] for r in body["Resources"]] == [str(USER_ID)]


class TestBreakGlassMutationsAreRefused:
    """A full SCIM sweep must leave the break-glass row untouched."""

    def test_put_returns_404_and_never_updates(self, scim_client: Callable[..., TestClient]) -> None:
        client = scim_client()
        with (
            patch("farna.api.routes.scim.scim_get_user", return_value=_BREAK_GLASS),
            patch("farna.api.routes.scim.scim_update_user", new=AsyncMock()) as update,
            patch("farna.api.routes.scim.scim_deactivate_user", new=AsyncMock()) as deactivate,
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.put(f"/scim/v2/Users/{USER_ID}", json=USER_CREATE_BODY, headers=AUTH_HEADERS)
        assert resp.status_code == 404
        update.assert_not_awaited()
        deactivate.assert_not_awaited()

    def test_put_deactivate_returns_404_and_never_deactivates(self, scim_client: Callable[..., TestClient]) -> None:
        client = scim_client()
        body = {**USER_CREATE_BODY, "active": False}
        with (
            patch("farna.api.routes.scim.scim_get_user", return_value=_BREAK_GLASS),
            patch("farna.api.routes.scim.scim_deactivate_user", new=AsyncMock()) as deactivate,
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.put(f"/scim/v2/Users/{USER_ID}", json=body, headers=AUTH_HEADERS)
        assert resp.status_code == 404
        deactivate.assert_not_awaited()

    def test_patch_deactivate_returns_404_and_never_deactivates(self, scim_client: Callable[..., TestClient]) -> None:
        client = scim_client()
        with (
            patch("farna.api.routes.scim.scim_get_user", return_value=_BREAK_GLASS),
            patch("farna.api.routes.scim.scim_deactivate_user", new=AsyncMock()) as deactivate,
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.patch(f"/scim/v2/Users/{USER_ID}", json=PATCH_USER_BODY, headers=AUTH_HEADERS)
        assert resp.status_code == 404
        deactivate.assert_not_awaited()

    def test_delete_returns_404_and_never_deletes(self, scim_client: Callable[..., TestClient]) -> None:
        client = scim_client()
        with (
            patch("farna.api.routes.scim._resolve_scim_admin_caller", new=AsyncMock(return_value=USER_ID)),
            patch("farna.api.routes.scim.scim_get_user", return_value=_BREAK_GLASS),
            patch("farna.api.routes.scim.scim_delete_user_by_id", new=AsyncMock(return_value=True)) as delete,
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.delete(f"/scim/v2/Users/{USER_ID}", headers=AUTH_HEADERS)
        assert resp.status_code == 404
        delete.assert_not_awaited()

    def test_create_email_collision_returns_a_generic_conflict(self, scim_client: Callable[..., TestClient]) -> None:
        """FAR-3231: a break-glass collision is indistinguishable from an ordinary one.

        The break-glass 409 detail must be byte-for-byte identical to the 409 an
        ordinary live-membership collision returns. A distinguishable detail is
        an enumeration oracle: a provisioning client could tell a break-glass
        account apart from an ordinary one.
        """
        client = scim_client()

        # Break-glass collision: refused before the membership lookup.
        with (
            patch("farna.api.routes.scim.scim_create_user", new=AsyncMock()) as create,
            patch("farna.api.routes.scim.get_account_by_email", new=AsyncMock(return_value=_BREAK_GLASS)),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            break_glass_resp = client.post("/scim/v2/Users", json=USER_CREATE_BODY, headers=AUTH_HEADERS)
        create.assert_not_awaited()

        # Ordinary collision: an existing human with a live membership in this org.
        live_membership = MagicMock()
        live_membership.deactivated_at = None
        live_membership.scim_deleted_at = None
        with (
            patch("farna.api.routes.scim.scim_create_user", new=AsyncMock()) as create,
            patch("farna.api.routes.scim.get_account_by_email", new=AsyncMock(return_value=make_user())),
            patch(
                "farna.api.routes.scim.get_membership_by_account_and_org",
                new=AsyncMock(return_value=live_membership),
            ),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            ordinary_resp = client.post("/scim/v2/Users", json=USER_CREATE_BODY, headers=AUTH_HEADERS)
        create.assert_not_awaited()

        assert break_glass_resp.status_code == 409
        assert ordinary_resp.status_code == 409
        # Everything the client can see must be identical: no enumeration
        # oracle. ``request_id`` is per-request by design and carries no signal.
        assert _without_request_id(break_glass_resp.json()) == _without_request_id(ordinary_resp.json())
        assert break_glass_resp.json()["detail"] == f"User with userName {USER_CREATE_BODY['userName']} already exists"
        # And neither discloses that the collision was break-glass.
        assert "break" not in break_glass_resp.text.lower()

    def test_create_duplicate_key_race_returns_the_same_conflict(self, scim_client: Callable[..., TestClient]) -> None:
        """The last-resort duplicate-key path is indistinguishable too.

        A create that races past the pre-create check surfaces as an
        ``IntegrityError``. It must answer with the same status and the same
        detail as the pre-create refusals — any other wording would make the
        message an oracle for the colliding account's kind.
        """
        client = scim_client()
        with (
            patch(
                "farna.api.routes.scim.scim_create_user",
                new=AsyncMock(side_effect=IntegrityError("INSERT", {}, ValueError("duplicate key"))),
            ),
            patch("farna.api.routes.scim.get_account_by_email", new=AsyncMock(return_value=None)),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.post("/scim/v2/Users", json=USER_CREATE_BODY, headers=AUTH_HEADERS)

        assert resp.status_code == 409
        assert resp.json()["detail"] == f"User with userName {USER_CREATE_BODY['userName']} already exists"


class TestBreakGlassRefusalIsAudited:
    def test_put_refusal_records_a_machine_error_event(self, scim_client: Callable[..., TestClient]) -> None:
        """FAR-3232: the refused attempt is recorded, with its reason + target."""
        client = scim_client()
        with (
            patch("farna.api.routes.scim.scim_get_user", new=AsyncMock(return_value=_BREAK_GLASS)),
            patch("farna.core.audit_coverage.append_audit_event", new=AsyncMock()) as append,
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.put(f"/scim/v2/Users/{USER_ID}", json=USER_CREATE_BODY, headers=AUTH_HEADERS)
        assert resp.status_code == 404
        append.assert_awaited_once()
        kwargs = append.call_args.kwargs
        assert kwargs["actor_user_id"] is None
        assert kwargs["resource_id"] == USER_ID
        payload = kwargs["payload_json"]
        assert payload["outcome"] == "error"
        assert payload["principal_kind"] == "machine"
        assert payload["channel"] == "scim"
        assert payload["reason"] == "break_glass_protected"


class TestBreakGlassGroupMembership:
    def test_patch_group_add_member_rejects_a_break_glass_target(self, scim_client: Callable[..., TestClient]) -> None:
        """FAR-3230: a break-glass member is a 400 invalidValue, not a silent skip."""
        client = scim_client()
        team = make_team()
        body = {
            "schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
            "Operations": [{"op": "add", "path": "members", "value": [{"value": str(USER_ID)}]}],
        }
        with (
            patch("farna.api.routes.scim.scim_get_group", return_value=team),
            patch("farna.api.routes.scim.scim_get_user", return_value=_BREAK_GLASS),
            patch("farna.api.routes.scim.scim_add_group_member", new=AsyncMock()) as add_member,
            patch("farna.api.routes.scim.scim_list_group_members", return_value=[]),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.patch(f"/scim/v2/Groups/{TEAM_ID}", json=body, headers=AUTH_HEADERS)
        detail = assert_scim_error(resp, 400, scim_type="invalidValue")["detail"]
        assert str(USER_ID) in detail
        # The refusal is generic: the response never reveals break-glass status.
        assert "break" not in resp.text.lower()
        add_member.assert_not_awaited()
