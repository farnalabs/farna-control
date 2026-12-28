"""``has_membership_outside_org`` counts every membership, removed ones included."""

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from farna.db.crud import org_membership as crud

_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")


@pytest.mark.parametrize(
    ("org_ids", "expected"),
    [([], False), ([_ORG_ID], False), ([_ORG_ID, uuid.uuid4()], True)],
    ids=["none", "own-org-only", "another-org"],
)
async def test_has_membership_outside_org(org_ids: list[uuid.UUID], expected: bool) -> None:
    memberships = [MagicMock(organisation_id=org_id) for org_id in org_ids]
    listing = AsyncMock(return_value=memberships)
    with (
        patch.object(crud, "bootstrap_read", MagicMock()),
        patch.object(crud, "list_memberships_for_account", listing),
    ):
        result = await crud.has_membership_outside_org(AsyncMock(), uuid.uuid4(), _ORG_ID)

    assert result is expected
    assert "active_only" not in listing.await_args.kwargs
