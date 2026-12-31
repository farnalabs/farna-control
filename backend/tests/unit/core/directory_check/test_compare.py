"""Each finding type the comparison reports (FAR-3735)."""

from __future__ import annotations

import uuid
from unittest.mock import patch

from farna.core.directory_check import compare as mod
from farna.core.directory_check.base import DirectorySnapshot, DirectoryUser
from farna.core.directory_check.compare import LinkedTeam, LocalAccount, compare

_TEAM = uuid.UUID(int=1)


def _account(number: int, email: str | None = None, external_id: str | None = None) -> LocalAccount:
    return LocalAccount(account_id=uuid.UUID(int=100 + number), email=email or f"a{number}@x.io", display_name=f"A{number}", scim_external_id=external_id)


def _user(user_id: str, email: str, *, disabled: bool = False, nickname: str | None = None) -> DirectoryUser:
    return DirectoryUser(id=user_id, disabled=disabled, emails=(email, email), mail_nickname=nickname)


def _snapshot(users: list[DirectoryUser], members: set[str]) -> DirectorySnapshot:
    return DirectorySnapshot(users={u.id: u for u in users}, group_members={"g": frozenset(members)})


def _team(*accounts: LocalAccount) -> LinkedTeam:
    return LinkedTeam(team_id=_TEAM, name="Platform", group_ids=("g",), member_ids=frozenset(a.account_id for a in accounts))


def _types(result: mod.Comparison) -> list[tuple[str, str | None]]:
    return [(f["type"], f["email"]) for f in result.findings]


def test_matching_team_and_group_has_no_findings() -> None:
    scim = _account(1, external_id="u1")
    local = _account(2, email="A2@X.io")
    users = [_user("u1", "a1@x.io"), _user("u2", "a2@x.io")]

    result = compare([scim, local], [_team(scim, local)], _snapshot(users, {"u1", "u2"}), "id")

    assert not result.findings
    assert (result.counts["total"], result.counts["accounts_checked"], result.counts["teams_checked"], result.counts["directory_users"]) == (0, 2, 1, 2)


def test_missing_from_group_distinguishes_scim_managed_members() -> None:
    scim = _account(1, external_id="u1")
    local = _account(2)

    result = compare([scim, local], [_team(scim, local)], _snapshot([_user("u1", "a1@x.io"), _user("u2", "a2@x.io")], set()), "id")

    assert _types(result) == [("scim_missing_from_group", "a1@x.io"), ("local_missing_from_group", "a2@x.io")]


def test_group_members_without_a_team_seat_or_an_account() -> None:
    outsider = _account(1)
    users = [_user("u1", "a1@x.io"), _user("u9", "stranger@x.io"), DirectoryUser(id="u8", disabled=False)]

    result = compare([outsider], [_team()], _snapshot(users, {"u1", "u9", "u8"}), "id")

    assert _types(result) == [("group_member_not_in_team", "a1@x.io"), ("group_member_without_account", None), ("group_member_without_account", "stranger@x.io")]


def test_disabled_deleted_and_unmatched_users() -> None:
    disabled = _account(1, external_id="u1")
    deleted = _account(2, external_id="gone")
    unknown = _account(3)
    bystander = _account(4)
    users = [_user("u1", "a1@x.io", disabled=True)]

    result = compare([disabled, deleted, unknown, bystander], [_team(disabled, unknown)], _snapshot(users, {"u1"}), "id")

    assert _types(result) == [("disabled_in_directory", "a1@x.io"), ("not_found_in_directory", "a2@x.io"), ("unmatched_user", "a3@x.io")]


def test_a_shared_email_cannot_be_matched() -> None:
    account = _account(1)
    users = [_user("u1", "a1@x.io"), _user("u2", "a1@x.io")]

    result = compare([account], [_team(account)], _snapshot(users, set()), "id")

    assert _types(result) == [("unmatched_user", "a1@x.io")]


def test_an_email_match_cannot_take_a_scim_members_directory_user() -> None:
    local = _account(1, email="a@x.io")
    scim = _account(2, email="b@x.io", external_id="u1")

    result = compare([local, scim], [_team(scim)], _snapshot([_user("u1", "a@x.io")], {"u1"}), "id")

    assert _types(result) == [("unmatched_user", "a@x.io")]


def test_mail_nickname_matching_ignores_case() -> None:
    scim = _account(1, external_id="Sam.Jones")
    users = [_user("u1", "other@x.io", nickname="sam.jones"), _user("u2", "b@x.io")]

    result = compare([scim], [_team(scim)], _snapshot(users, {"u1"}), "mail_nickname")

    assert not result.findings


def test_findings_are_bounded_and_marked_truncated() -> None:
    accounts = [_account(n) for n in range(3)]

    with patch.object(mod, "MAX_FINDINGS", 2):
        result = compare(accounts, [_team(*accounts)], _snapshot([], set()), "id")

    assert (len(result.findings), result.counts["total"], result.truncated) == (2, 3, True)
