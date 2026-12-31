"""Compare team membership with a directory snapshot. Pure: no I/O, no writes.

Matching a Farna Control account to a directory user:

* A SCIM-managed account (its membership carries an ``externalId``) is matched
  by that value against the directory user id or ``mailNickname``.
* Any other account is matched by email address.

Teams are never matched by name: only the administrator's explicit links count.
"""

from __future__ import annotations

import uuid
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass
from typing import Any, Final

from farna.core.directory_check.base import MATCH_MAIL_NICKNAME, DirectorySnapshot, DirectoryUser

SCIM_MISSING_FROM_GROUP: Final[str] = "scim_missing_from_group"
LOCAL_MISSING_FROM_GROUP: Final[str] = "local_missing_from_group"
GROUP_MEMBER_NOT_IN_TEAM: Final[str] = "group_member_not_in_team"
GROUP_MEMBER_WITHOUT_ACCOUNT: Final[str] = "group_member_without_account"
DISABLED_IN_DIRECTORY: Final[str] = "disabled_in_directory"
NOT_FOUND_IN_DIRECTORY: Final[str] = "not_found_in_directory"
UNMATCHED_USER: Final[str] = "unmatched_user"
FINDING_TYPES: Final[tuple[str, ...]] = (
    SCIM_MISSING_FROM_GROUP,
    LOCAL_MISSING_FROM_GROUP,
    GROUP_MEMBER_NOT_IN_TEAM,
    GROUP_MEMBER_WITHOUT_ACCOUNT,
    DISABLED_IN_DIRECTORY,
    NOT_FOUND_IN_DIRECTORY,
    UNMATCHED_USER,
)
MAX_FINDINGS: Final[int] = 500


@dataclass(frozen=True, slots=True)
class LocalAccount:
    """An account that is active in the organisation."""

    account_id: uuid.UUID
    email: str | None
    display_name: str
    scim_external_id: str | None


@dataclass(frozen=True, slots=True)
class LinkedTeam:
    team_id: uuid.UUID
    name: str
    group_ids: tuple[str, ...]
    member_ids: frozenset[uuid.UUID]


@dataclass(frozen=True, slots=True)
class Finding:
    type: str
    team_id: str | None = None
    team_name: str | None = None
    account_id: str | None = None
    email: str | None = None
    display_name: str | None = None
    directory_user_id: str | None = None


@dataclass(frozen=True, slots=True)
class Comparison:
    findings: list[dict[str, Any]]
    counts: dict[str, int]
    truncated: bool


def _index(users: Iterable[DirectoryUser], keys: str) -> dict[str, list[str]]:
    index: dict[str, list[str]] = {}
    for user in users:
        values = user.emails if keys == "email" else (user.mail_nickname or "",)
        for value in {v.casefold() for v in values if v}:
            index.setdefault(value, []).append(user.id)
    return index


def _match(accounts: Sequence[LocalAccount], snapshot: DirectorySnapshot, match_attribute: str) -> tuple[dict[uuid.UUID, str], set[uuid.UUID]]:
    """Return ``(account -> directory user id, ambiguously matched accounts)``."""
    by_email = _index(snapshot.users.values(), "email")
    by_nickname = _index(snapshot.users.values(), "nickname")
    matched: dict[uuid.UUID, str] = {}
    ambiguous: set[uuid.UUID] = set()
    # SCIM accounts claim their directory user first, so an email match cannot take it.
    for account in sorted(accounts, key=lambda a: (a.scim_external_id is None, str(a.account_id))):
        external_id = account.scim_external_id
        if external_id is None:
            candidates = by_email.get((account.email or "").casefold(), [])
        elif match_attribute == MATCH_MAIL_NICKNAME:
            candidates = by_nickname.get(external_id.casefold(), [])
        else:
            candidates = [external_id] if external_id in snapshot.users else []
        free = [user_id for user_id in candidates if user_id not in matched.values()]
        if len(candidates) == 1 and free:
            matched[account.account_id] = free[0]
        elif candidates:
            ambiguous.add(account.account_id)
    return matched, ambiguous


def _account_finding(kind: str, account: LocalAccount, team: LinkedTeam | None = None, directory_user_id: str | None = None) -> Finding:
    return Finding(
        type=kind,
        team_id=str(team.team_id) if team else None,
        team_name=team.name if team else None,
        account_id=str(account.account_id),
        email=account.email,
        display_name=account.display_name,
        directory_user_id=directory_user_id,
    )


def _account_findings(
    accounts: Sequence[LocalAccount],
    snapshot: DirectorySnapshot,
    matched: dict[uuid.UUID, str],
    ambiguous: set[uuid.UUID],
    in_linked_team: set[uuid.UUID],
) -> Iterable[Finding]:
    for account in accounts:
        user_id = matched.get(account.account_id)
        if user_id is not None:
            if snapshot.users[user_id].disabled:
                yield _account_finding(DISABLED_IN_DIRECTORY, account, directory_user_id=user_id)
        elif account.account_id in ambiguous:
            yield _account_finding(UNMATCHED_USER, account)
        elif account.scim_external_id is not None:
            yield _account_finding(NOT_FOUND_IN_DIRECTORY, account)
        elif account.account_id in in_linked_team:
            yield _account_finding(UNMATCHED_USER, account)


def _team_findings(
    team: LinkedTeam,
    accounts: dict[uuid.UUID, LocalAccount],
    snapshot: DirectorySnapshot,
    matched: dict[uuid.UUID, str],
) -> Iterable[Finding]:
    expected: set[str] = set()
    for group_id in team.group_ids:
        expected |= snapshot.group_members[group_id]
    for account_id in team.member_ids & accounts.keys():
        account = accounts[account_id]
        user_id = matched.get(account_id)
        if user_id is not None and user_id not in expected:
            kind = SCIM_MISSING_FROM_GROUP if account.scim_external_id is not None else LOCAL_MISSING_FROM_GROUP
            yield _account_finding(kind, account, team, user_id)
    owners = {user_id: account_id for account_id, user_id in matched.items()}
    for user_id in expected:
        owner = owners.get(user_id)
        if owner is None:
            user = snapshot.users[user_id]
            yield Finding(
                type=GROUP_MEMBER_WITHOUT_ACCOUNT,
                team_id=str(team.team_id),
                team_name=team.name,
                email=user.emails[0] if user.emails else None,
                directory_user_id=user_id,
            )
        elif owner not in team.member_ids:
            yield _account_finding(GROUP_MEMBER_NOT_IN_TEAM, accounts[owner], team, user_id)


def compare(
    accounts: Sequence[LocalAccount],
    teams: Sequence[LinkedTeam],
    snapshot: DirectorySnapshot,
    match_attribute: str,
) -> Comparison:
    """Every difference between the linked teams and their directory groups."""
    by_id = {account.account_id: account for account in accounts}
    matched, ambiguous = _match(accounts, snapshot, match_attribute)
    in_linked_team = {account_id for team in teams for account_id in team.member_ids}
    found = list(_account_findings(accounts, snapshot, matched, ambiguous, in_linked_team))
    for team in teams:
        found.extend(_team_findings(team, by_id, snapshot, matched))
    found.sort(key=lambda f: (FINDING_TYPES.index(f.type), f.team_name or "", f.email or "", f.directory_user_id or "", f.account_id or ""))
    by_type = Counter(f.type for f in found)
    counts = {kind: by_type.get(kind, 0) for kind in FINDING_TYPES}
    counts.update(total=len(found), accounts_checked=len(accounts), teams_checked=len(teams), directory_users=len(snapshot.users))
    return Comparison(findings=[asdict(f) for f in found[:MAX_FINDINGS]], counts=counts, truncated=len(found) > MAX_FINDINGS)
