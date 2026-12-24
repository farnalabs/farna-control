"""Unit tests for the RFC 7644 SCIM filter parser (FAR-3219).

Two layers:

* **Parser.** Which filters are accepted and which are rejected as
  ``invalidFilter``. These build SQLAlchemy predicates without touching a
  database.
* **Semantics.** The compiled predicates are executed against a real in-memory
  SQLite session so ``eq`` / ``ne`` / ``co`` / ``sw`` / ``ew`` / ``pr``,
  ``and`` / ``or`` / ``not`` / parentheses, ``emails.value``, ``active`` and
  ``id`` are proven to match the right rows — and that hostile input is matched
  literally as DATA, never as SQL or a LIKE wildcard.

Before FAR-3219 the ``filter`` query parameter was a ``%whole string% ILIKE``
substring search, so ``userName eq "x"`` matched nothing; these tests assert the
new grammar end to end. The final class exercises the CRUD list helpers with a
parsed expression, proving it reaches both the count and the page query.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import ColumnElement, MetaData, select
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from farna.api.scim.filter import (
    MAX_FILTER_DEPTH,
    MAX_FILTER_LENGTH,
    ScimFilterError,
    parse_group_filter,
    parse_user_filter,
)
from farna.db.crud.scim import scim_list_groups, scim_list_users
from farna.db.models.account import Account
from farna.db.models.org_membership import OrgMembership
from farna.db.models.organisation import Organisation
from farna.db.models.team import Team

_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_ALICE = uuid.UUID("00000000-0000-0000-0000-000000000010")
_BOB = uuid.UUID("00000000-0000-0000-0000-000000000011")
_CAROL = uuid.UUID("00000000-0000-0000-0000-000000000012")
_BANNED = uuid.UUID("00000000-0000-0000-0000-000000000013")
_WEIRD = uuid.UUID("00000000-0000-0000-0000-000000000014")
_DELETED = uuid.UUID("00000000-0000-0000-0000-000000000019")
_ENG = uuid.UUID("00000000-0000-0000-0000-000000000020")
_SALES = uuid.UUID("00000000-0000-0000-0000-000000000021")
_ENG_OPS = uuid.UUID("00000000-0000-0000-0000-000000000022")

_TABLES = [Organisation.__table__, Account.__table__, OrgMembership.__table__, Team.__table__]

_VISIBLE_EMAILS = {
    "alice@example.com",
    "bob@example.com",
    "carol@example.com",
    "banned@example.com",
    "weird%_@example.com",
}
_EFFECTIVELY_ACTIVE = {"alice@example.com", "bob@example.com", "weird%_@example.com"}
_EFFECTIVELY_INACTIVE = {"carol@example.com", "banned@example.com"}
_ALL_MEMBERSHIP_EMAILS = _VISIBLE_EMAILS | {"deleted@example.com"}

#: Injection-shaped inputs that MUST be treated as data, never as SQL. A mix of
#: statement terminators, boolean tautologies, SQL keywords and LIKE wildcards.
_INJECTION_PAYLOADS = [
    "'; DROP TABLE accounts; --",
    "' OR '1'='1",
    "1; DELETE FROM accounts",
    "%",
    "%%",
    "_",
    "a%b_c",
    "/* comment */",
    "--",
    "\\",
    'admin" --',
    "UNION SELECT email FROM accounts",
]


def _account(account_id: uuid.UUID, email: str, display_name: str, *, active: bool = True) -> Account:
    return Account(
        id=account_id,
        email=email,
        display_name=display_name,
        kind="human",
        auth_provider="local",
        active=active,
        is_break_glass=False,
        preferences={},
    )


def _membership(
    account_id: uuid.UUID,
    *,
    deactivated_at: datetime | None = None,
    scim_deleted_at: datetime | None = None,
    scim_external_id: str | None = None,
) -> OrgMembership:
    return OrgMembership(
        organisation_id=_ORG_ID,
        account_id=account_id,
        role="runner",
        deactivated_at=deactivated_at,
        scim_deleted_at=scim_deleted_at,
        scim_external_id=scim_external_id,
    )


def _team(team_id: uuid.UUID, name: str, *, scim_external_id: str | None = None) -> Team:
    return Team(
        id=team_id,
        organisation_id=_ORG_ID,
        name=name,
        account_id=_ALICE,
        notification_endpoints=[],
        settings={},
        scim_external_id=scim_external_id,
    )


async def _seed(session: AsyncSession) -> None:
    async with session.begin():
        session.add(Organisation(id=_ORG_ID, name="Filter Org", slug="filter-org"))
        # Every account has a membership; SCIM users are membership-scoped.
        session.add(_account(_ALICE, "alice@example.com", "Alice Smith"))
        session.add(_account(_BOB, "bob@example.com", "Bob Jones"))
        session.add(_account(_CAROL, "carol@example.com", "Carol White"))
        session.add(_account(_BANNED, "banned@example.com", "Banned User", active=False))
        session.add(_account(_WEIRD, "weird%_@example.com", "Weird Percent"))
        session.add(_account(_DELETED, "deleted@example.com", "Deleted User"))
        session.add(_membership(_ALICE, scim_external_id="ext-alice"))
        session.add(_membership(_BOB, scim_external_id="ext-bob"))
        session.add(
            _membership(
                _CAROL,
                deactivated_at=datetime(2025, 1, 1, tzinfo=UTC),
                scim_external_id="ext-carol",
            )
        )
        session.add(_membership(_BANNED, scim_external_id="ext-banned"))
        session.add(_membership(_WEIRD, scim_external_id="ext-weird"))
        session.add(
            _membership(
                _DELETED,
                deactivated_at=datetime(2025, 1, 1, tzinfo=UTC),
                scim_deleted_at=datetime(2025, 1, 1, tzinfo=UTC),
                scim_external_id="ext-deleted",
            )
        )
        session.add(_team(_ENG, "Engineering", scim_external_id="ext-eng"))
        session.add(_team(_SALES, "Sales", scim_external_id="ext-sales"))
        session.add(_team(_ENG_OPS, "Engine Ops", scim_external_id="ext-eng-ops"))


@pytest.fixture
async def session(tmp_path: Path) -> AsyncGenerator[AsyncSession, None]:
    engine: AsyncEngine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'scim-filter.db'}")
    metadata = MetaData()
    for table in _TABLES:
        table.to_metadata(metadata)
    async with engine.begin() as conn:
        await conn.run_sync(metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as db_session:
        await _seed(db_session)
        yield db_session
    await engine.dispose()


async def _matched_emails(db_session: AsyncSession, filter_text: str) -> set[str]:
    expression = parse_user_filter(filter_text)
    statement = select(Account.email).join(OrgMembership, Account.id == OrgMembership.account_id).where(OrgMembership.organisation_id == _ORG_ID, expression)
    result = await db_session.execute(statement)
    return {email for email in result.scalars().all() if email is not None}


async def _matched_group_names(db_session: AsyncSession, filter_text: str) -> set[str]:
    expression = parse_group_filter(filter_text)
    statement = select(Team.name).where(Team.organisation_id == _ORG_ID, Team.deleted_at.is_(None), expression)
    result = await db_session.execute(statement)
    return set(result.scalars().all())


def _bound_values(expression: Any) -> set[str]:
    """Return the bound parameter values a compiled predicate carries (lowered)."""
    return {str(value).lower() for value in expression.compile().params.values()}


def _escape_like(value: str) -> str:
    """Reproduce SQLAlchemy's autoescape: double ``/``, then prefix ``%``/``_``."""
    return value.replace("/", "//").replace("%", "/%").replace("_", "/_").lower()


# ── Accepted grammar ─────────────────────────────────────────────────


class TestAcceptedGrammar:
    @pytest.mark.parametrize(
        "filter_text",
        [
            'userName eq "bjensen@example.com"',
            'id eq "2819c223-7f76-453a-919d-413861904646"',
            'displayName eq "Jane Doe"',
            'emails.value eq "a@b.com"',
            'userName ne "x"',
            'userName co "ali"',
            'userName sw "ali"',
            'userName ew "com"',
            'externalId eq "ext-alice"',
            "externalId pr",
            'externalId co "alice"',
            "active pr",
            "active eq true",
            "userName pr",
            "userName eq true",
            'id ne "2819c223-7f76-453a-919d-413861904646"',
            "id pr",
            "active ne true",
            'userName eq "x" and active eq true',
            'userName eq "a" or userName eq "b"',
            'not (userName eq "a")',
            '(userName eq "a" or userName eq "b") and active eq false',
        ],
        ids=[
            "userName-eq",
            "id-eq",
            "displayName-eq",
            "emails-value-eq",
            "userName-ne",
            "userName-co",
            "userName-sw",
            "userName-ew",
            "externalId-eq",
            "externalId-pr",
            "externalId-co",
            "active-pr",
            "active-eq-true",
            "userName-pr",
            "userName-eq-true-literal",
            "id-ne",
            "id-pr",
            "active-ne-true",
            "and",
            "or",
            "not",
            "parens-and",
        ],
    )
    def test_user_filter_parses(self, filter_text: str) -> None:
        expression = parse_user_filter(filter_text)
        assert isinstance(expression, ColumnElement)

    @pytest.mark.parametrize(
        "filter_text",
        [
            'displayName eq "Engineering"',
            'displayName co "Eng"',
            'displayName sw "Eng"',
            'displayName ew "eering"',
            'externalId eq "ext-eng"',
            "externalId pr",
            'id eq "00000000-0000-0000-0000-000000000020"',
            "displayName pr",
            'displayName eq "Engineering" and displayName ne "Sales"',
        ],
        ids=[
            "displayName-eq",
            "displayName-co",
            "displayName-sw",
            "displayName-ew",
            "externalId-eq",
            "externalId-pr",
            "id-eq",
            "displayName-pr",
            "and-ne",
        ],
    )
    def test_group_filter_parses(self, filter_text: str) -> None:
        expression = parse_group_filter(filter_text)
        assert isinstance(expression, ColumnElement)

    def test_keywords_and_operators_are_case_insensitive(self) -> None:
        lowered = parse_user_filter('userName eq "a" and active eq true')
        mixed = parse_user_filter('userName EQ "a" AND active EQ TRUE')
        assert bool(str(lowered)) is True
        assert str(lowered) == str(mixed)

    def test_boolean_value_may_be_quoted(self) -> None:
        quoted = parse_user_filter('active eq "true"')
        unquoted = parse_user_filter("active eq true")
        assert str(quoted) == str(unquoted)


# ── Rejected grammar (400 invalidFilter) ─────────────────────────────


def _long_filter() -> str:
    return 'userName eq "' + ("a" * (MAX_FILTER_LENGTH + 1)) + '"'


def _deep_filter() -> str:
    depth = MAX_FILTER_DEPTH + 2
    return ("(" * depth) + 'userName eq "a"' + (")" * depth)


#: A deterministic corpus of malformed or unsupported filters. Each MUST raise
#: ScimFilterError (the route maps it to 400 invalidFilter), never a 500 and
#: never a silently-empty result.
_MALFORMED_FILTERS = [
    "",
    "   ",
    "userName",
    "userName eq",
    'userName gt "x"',
    'userName le "x"',
    'nope eq "x"',
    '(userName eq "a"',
    'userName eq "a")',
    "userName eq alice",
    'active co "x"',
    'id co "abc"',
    'id eq "not-a-uuid"',
    "id eq true",
    'active eq "yes"',
    'userName eq "unterminated',
    'userName eq "a" and',
    'and userName eq "a"',
    'userName eq "a" or or userName eq "b"',
    "()",
    'userName eq "a" "b"',
    'userName..value eq "a"',
    'userName eq "a" ;',
]


class TestRejectedGrammar:
    @pytest.mark.parametrize("filter_text", _MALFORMED_FILTERS)
    def test_malformed_filter_raises(self, filter_text: str) -> None:
        with pytest.raises(ScimFilterError):
            parse_user_filter(filter_text)

    def test_unknown_attribute_names_the_attribute(self) -> None:
        with pytest.raises(ScimFilterError, match="nope"):
            parse_user_filter('nope eq "x"')

    def test_unsupported_operator_names_the_operator(self) -> None:
        with pytest.raises(ScimFilterError, match="gt"):
            parse_user_filter('userName gt "x"')

    def test_group_allowlist_rejects_a_user_attribute(self) -> None:
        with pytest.raises(ScimFilterError, match="userName"):
            parse_group_filter('userName eq "x"')

    def test_user_allowlist_rejects_a_group_attribute(self) -> None:
        with pytest.raises(ScimFilterError):
            parse_user_filter('displayName eq "Engineering" and members eq "x"')

    def test_over_long_filter_is_rejected(self) -> None:
        with pytest.raises(ScimFilterError, match="maximum length"):
            parse_user_filter(_long_filter())

    def test_too_deep_filter_is_rejected(self) -> None:
        with pytest.raises(ScimFilterError, match="deeper than"):
            parse_user_filter(_deep_filter())


# ── String escapes (RFC 7644 uses JSON string syntax) ────────────────


class TestStringEscapes:
    def test_escaped_quote_is_decoded(self) -> None:
        expression = parse_user_filter('userName eq "a\\"b"')
        assert 'a"b' in _bound_values(expression)

    def test_unicode_escape_is_decoded(self) -> None:
        expression = parse_user_filter('userName eq "\\u0041"')
        assert "a" in _bound_values(expression)

    def test_surrogate_pair_is_decoded_to_one_code_point(self) -> None:
        expression = parse_user_filter('userName eq "\\ud83d\\ude00"')
        assert "\U0001f600" in _bound_values(expression)

    @pytest.mark.parametrize(
        "filter_text",
        [
            'userName eq "\\ud83d"',  # lone high surrogate at the end
            'userName eq "\\ud83dA"',  # high surrogate not followed by \u
            'userName eq "\\ud83d\\u0041"',  # high surrogate followed by a non-low code unit
            'userName eq "\\ude00"',  # lone low surrogate
        ],
        ids=["high-at-end", "high-then-text", "high-then-non-low", "low-alone"],
    )
    def test_unpaired_surrogate_is_rejected(self, filter_text: str) -> None:
        with pytest.raises(ScimFilterError, match="surrogate"):
            parse_user_filter(filter_text)

    def test_nul_escape_is_rejected(self) -> None:
        with pytest.raises(ScimFilterError, match="NUL"):
            parse_user_filter('userName eq "a\\u0000b"')

    def test_raw_nul_is_rejected(self) -> None:
        with pytest.raises(ScimFilterError, match="NUL"):
            parse_user_filter('userName eq "a\x00b"')

    def test_unknown_escape_keeps_the_character(self) -> None:
        expression = parse_user_filter('userName eq "a\\qb"')
        assert "aqb" in _bound_values(expression)

    @pytest.mark.parametrize("filter_text", ['userName eq "\\uZZZZ"', 'userName eq "\\u12"'])
    def test_invalid_unicode_escape_is_rejected(self, filter_text: str) -> None:
        with pytest.raises(ScimFilterError, match="Invalid"):
            parse_user_filter(filter_text)

    def test_unterminated_escape_is_rejected(self) -> None:
        with pytest.raises(ScimFilterError, match="Unterminated escape"):
            parse_user_filter('userName eq "a\\')


# ── Injection safety: values are data, never SQL / wildcards ─────────


class TestInjectionIsData:
    @pytest.mark.parametrize("payload", _INJECTION_PAYLOADS)
    def test_equality_binds_the_payload_and_never_interpolates_it(self, payload: str) -> None:
        expression = parse_user_filter(f"userName eq {json.dumps(payload)}")
        # The payload is carried as a BOUND parameter, never spliced into SQL
        # text: if it were interpolated it would not appear among the params.
        assert payload.lower() in _bound_values(expression)
        assert f"'{payload}'" not in str(expression)

    @pytest.mark.parametrize("payload", ["%", "_", "a%b", "a_b", "%_%", "a/b"])
    def test_co_escapes_like_metacharacters(self, payload: str) -> None:
        expression = parse_user_filter(f"userName co {json.dumps(payload)}")
        # autoescape makes SQLAlchemy emit an explicit ESCAPE clause and carry
        # the value as a bound parameter; every LIKE metacharacter is prefixed
        # with the escape character, so it is matched literally.
        assert "ESCAPE" in str(expression)
        assert _bound_values(expression) == {_escape_like(payload)}

    async def test_wildcard_characters_match_literally(self, session: AsyncSession) -> None:
        # If ``%`` or ``_`` were treated as wildcards these would match everyone;
        # escaped, they match only the one address that really contains them.
        assert await _matched_emails(session, 'userName co "%"') == {"weird%_@example.com"}
        assert await _matched_emails(session, 'userName co "_"') == {"weird%_@example.com"}

    async def test_sql_keywords_are_matched_literally(self, session: AsyncSession) -> None:
        # No account email is the payload, so the literal match is empty...
        assert not await _matched_emails(session, "userName eq \"' OR '1'='1\"")
        # ...and the accounts table is still intact.
        result = await session.execute(select(Account.email))
        assert len(result.scalars().all()) == 6


# ── User filter semantics against real rows ──────────────────────────


class TestUserFilterSemantics:
    @pytest.mark.parametrize(
        ("filter_text", "expected"),
        [
            ('userName eq "alice@example.com"', {"alice@example.com"}),
            ('userName eq "ALICE@example.com"', {"alice@example.com"}),
            ('id eq "00000000-0000-0000-0000-000000000010"', {"alice@example.com"}),
            ('displayName eq "Alice Smith"', {"alice@example.com"}),
            ('emails.value eq "alice@example.com"', {"alice@example.com"}),
            ('userName ne "alice@example.com"', _ALL_MEMBERSHIP_EMAILS - {"alice@example.com"}),
            ('userName co "ali"', {"alice@example.com"}),
            ('userName sw "ali"', {"alice@example.com"}),
            ('displayName ew "Smith"', {"alice@example.com"}),
            ('externalId eq "ext-alice"', {"alice@example.com"}),
            ('externalId eq "EXT-ALICE"', {"alice@example.com"}),
            ("externalId pr", _ALL_MEMBERSHIP_EMAILS),
            (
                'externalId ne "ext-alice"',
                _ALL_MEMBERSHIP_EMAILS - {"alice@example.com"},
            ),
            ("active pr", _ALL_MEMBERSHIP_EMAILS),
            ("active eq true", _EFFECTIVELY_ACTIVE),
            ('active eq "true"', _EFFECTIVELY_ACTIVE),
            ("active eq false", _EFFECTIVELY_INACTIVE | {"deleted@example.com"}),
            ('active eq "false"', _EFFECTIVELY_INACTIVE | {"deleted@example.com"}),
            ("active ne false", _EFFECTIVELY_ACTIVE),
            ("not (active eq true)", _EFFECTIVELY_INACTIVE | {"deleted@example.com"}),
            ('id ne "00000000-0000-0000-0000-000000000010"', _ALL_MEMBERSHIP_EMAILS - {"alice@example.com"}),
            ('userName eq "alice@example.com" or userName eq "bob@example.com"', {"alice@example.com", "bob@example.com"}),
            ('userName co "example.com" and active eq false', _EFFECTIVELY_INACTIVE | {"deleted@example.com"}),
            (
                '(userName eq "alice@example.com" or userName eq "bob@example.com") and displayName sw "Alice"',
                {"alice@example.com"},
            ),
        ],
        ids=[
            "userName-eq",
            "userName-eq-case-insensitive",
            "id-eq",
            "displayName-eq",
            "emails-value-eq",
            "userName-ne",
            "userName-co",
            "userName-sw",
            "displayName-ew",
            "externalId-eq",
            "externalId-eq-case-insensitive",
            "externalId-pr",
            "externalId-ne",
            "active-pr",
            "active-eq-true",
            "active-eq-true-quoted",
            "active-eq-false",
            "active-eq-false-quoted",
            "active-ne-false",
            "not-active",
            "id-ne",
            "or",
            "co-and-inactive",
            "parens-and-sw",
        ],
    )
    async def test_user_filter_matches(self, session: AsyncSession, filter_text: str, expected: set[str]) -> None:
        assert await _matched_emails(session, filter_text) == expected

    async def test_active_is_the_conjunction_of_global_flag_and_live_membership(self, session: AsyncSession) -> None:
        active = await _matched_emails(session, "active eq true")
        assert "banned@example.com" not in active
        assert "carol@example.com" not in active
        inactive = await _matched_emails(session, "active eq false")
        assert "banned@example.com" in inactive
        assert "carol@example.com" in inactive

    async def test_display_name_filter_matches_the_rendered_stored_override(self, session: AsyncSession) -> None:
        async with session.begin():
            membership = (await session.execute(select(OrgMembership).where(OrgMembership.account_id == _ALICE))).scalar_one()
            membership.scim_display_name = "Stored Alice"
        assert await _matched_emails(session, 'displayName eq "Stored Alice"') == {"alice@example.com"}
        assert not await _matched_emails(session, 'displayName eq "Alice Smith"')

    async def test_unassigned_attributes_do_not_match_derived_or_lifecycle_fallbacks(self, session: AsyncSession) -> None:
        async with session.begin():
            membership = (await session.execute(select(OrgMembership).where(OrgMembership.account_id == _ALICE))).scalar_one()
            membership.scim_unassigned = ["active", "displayName", "emails"]
        assert "alice@example.com" not in await _matched_emails(session, 'displayName eq "Alice Smith"')
        assert "alice@example.com" not in await _matched_emails(session, 'displayName co "Alice"')
        assert "alice@example.com" not in await _matched_emails(session, 'displayName ne "Nobody"')
        assert "alice@example.com" not in await _matched_emails(session, "displayName pr")
        assert "alice@example.com" not in await _matched_emails(session, 'emails.value eq "alice@example.com"')
        assert "alice@example.com" not in await _matched_emails(session, "emails.value pr")
        assert "alice@example.com" not in await _matched_emails(session, "active eq true")
        assert "alice@example.com" not in await _matched_emails(session, "active eq false")
        assert "alice@example.com" not in await _matched_emails(session, "active pr")
        assert await _matched_emails(session, 'userName eq "alice@example.com"') == {"alice@example.com"}

    async def test_ne_excludes_null_rows(self, session: AsyncSession) -> None:
        # accounts.email is nullable at the DB level (a service principal has no
        # email). SQL ``<>`` yields UNKNOWN against NULL, so a NULL row is
        # excluded from both ``eq`` and ``ne`` — the intentional three-valued
        # semantics of the compiled predicate.
        service_id = uuid.UUID("00000000-0000-0000-0000-000000000015")
        async with session.begin():
            session.add(
                Account(
                    id=service_id,
                    email=None,
                    display_name="Service Principal",
                    kind="service",
                    auth_provider=None,
                    active=True,
                    is_break_glass=False,
                    preferences={},
                )
            )
            session.add(_membership(service_id))
        expression = parse_user_filter('userName ne "alice@example.com"')
        result = await session.execute(select(Account.id).join(OrgMembership, Account.id == OrgMembership.account_id).where(OrgMembership.organisation_id == _ORG_ID, expression))
        matched = set(result.scalars().all())
        assert service_id not in matched
        assert _BOB in matched


class TestStoredEmailFilterSemantics:
    """FAR-3554: ``emails.value`` matches every stored SCIM email value.

    A stored membership email list is the rendered source of truth; a
    never-stored list exposes the account-email fallback; an explicitly
    unassigned ``emails`` attribute matches nothing. The SQL is exercised on
    SQLite (this suite) and its PostgreSQL branch is pinned below and by the
    real-Postgres integration suite.
    """

    async def _mutate(
        self,
        session: AsyncSession,
        account_id: uuid.UUID,
        *,
        scim_emails: list[dict[str, object]] | None = None,
        scim_unassigned: list[str] | None = None,
    ) -> None:
        async with session.begin():
            membership = (await session.execute(select(OrgMembership).where(OrgMembership.account_id == account_id))).scalar_one()
            membership.scim_emails = scim_emails
            membership.scim_unassigned = scim_unassigned

    async def _seed_stored_emails(self, session: AsyncSession) -> None:
        await self._mutate(
            session,
            _ALICE,
            scim_emails=[
                {"value": "alice@example.com", "type": "work", "primary": True},
                {"value": "alice.home@example.com", "type": "home", "primary": False},
                {"value": "shared@example.com", "type": "other", "primary": False},
            ],
        )
        await self._mutate(
            session,
            _BOB,
            scim_emails=[{"value": "bob.stored@example.com", "type": "work", "primary": True}],
        )
        await self._mutate(session, _CAROL, scim_emails=None)
        await self._mutate(
            session,
            _BANNED,
            scim_emails=[{"value": "banned.stored@example.com", "type": "work", "primary": True}],
            scim_unassigned=["emails"],
        )
        await self._mutate(session, _WEIRD, scim_emails=None)
        await self._mutate(
            session,
            _DELETED,
            scim_emails=[{"value": "deleted.stored@example.com", "type": "work", "primary": True}],
        )

    @pytest.mark.parametrize(
        ("filter_text", "expected"),
        [
            pytest.param('emails.value eq "alice.home@example.com"', {"alice@example.com"}, id="secondary-stored-email"),
            pytest.param('emails.value eq "ALICE.HOME@EXAMPLE.COM"', {"alice@example.com"}, id="case-insensitive"),
            pytest.param('emails.value eq "alice@example.com"', {"alice@example.com"}, id="primary-stored-email"),
            pytest.param('emails.value eq "shared@example.com"', {"alice@example.com"}, id="third-stored-email"),
            pytest.param('emails.value eq "bob.stored@example.com"', {"bob@example.com"}, id="single-stored-email"),
            pytest.param('emails.value eq "bob@example.com"', set(), id="stored-list-replaces-account-fallback"),
            pytest.param('emails.value eq "carol@example.com"', {"carol@example.com"}, id="never-stored-account-fallback"),
            pytest.param('emails.value co "alice.home"', {"alice@example.com"}, id="contains-stored"),
            pytest.param('emails.value sw "alice.home"', {"alice@example.com"}, id="starts-with-stored"),
            pytest.param('emails.value ew ".home@example.com"', {"alice@example.com"}, id="ends-with-stored"),
            pytest.param('emails.value co "SHARED@EXAMPLE"', {"alice@example.com"}, id="contains-case-insensitive"),
            pytest.param('emails.value eq "banned.stored@example.com"', set(), id="unassigned-stored-no-match"),
            pytest.param('emails.value eq "banned@example.com"', set(), id="unassigned-fallback-no-match"),
            pytest.param(
                "emails.value pr",
                {"alice@example.com", "bob@example.com", "carol@example.com", "weird%_@example.com", "deleted@example.com"},
                id="present-across-stored-and-fallback",
            ),
            pytest.param(
                'emails.value ne "alice@example.com"',
                {"alice@example.com", "bob@example.com", "carol@example.com", "weird%_@example.com", "deleted@example.com"},
                id="ne-any-value-differs",
            ),
            pytest.param(
                'emails.value ne "carol@example.com"',
                {"alice@example.com", "bob@example.com", "weird%_@example.com", "deleted@example.com"},
                id="ne-excludes-only-equal-fallback",
            ),
        ],
    )
    async def test_emails_value_filter_matches_stored_entries(
        self,
        session: AsyncSession,
        filter_text: str,
        expected: set[str],
    ) -> None:
        await self._seed_stored_emails(session)
        assert await _matched_emails(session, filter_text) == expected

    async def test_unassigned_emails_excludes_every_operator(self, session: AsyncSession) -> None:
        await self._seed_stored_emails(session)
        for filter_text in (
            'emails.value eq "banned.stored@example.com"',
            'emails.value co "banned"',
            'emails.value sw "banned"',
            'emails.value ew "example.com"',
            'emails.value ne "someone@example.com"',
            "emails.value pr",
        ):
            assert "banned@example.com" not in await _matched_emails(session, filter_text)

    def test_postgresql_dialect_uses_jsonb_array_elements_and_sqlite_uses_json_each(self) -> None:
        expression = parse_user_filter('emails.value eq "alice@example.com"')
        pg_sql = str(select(Account.id).where(expression).compile(dialect=postgresql.dialect()))
        sqlite_sql = str(select(Account.id).where(expression).compile(dialect=sqlite.dialect()))
        assert "jsonb_array_elements" in pg_sql
        assert "json_each" not in pg_sql
        assert "json_each" in sqlite_sql
        assert "json_extract" in sqlite_sql
        assert "jsonb_array_elements" not in sqlite_sql
        default_sql = str(select(Account.id).where(expression))
        assert "jsonb_array_elements" in default_sql
        assert "json_each" not in default_sql


class TestGroupFilterSemantics:
    @pytest.mark.parametrize(
        ("filter_text", "expected"),
        [
            ('displayName eq "Engineering"', {"Engineering"}),
            ('displayName eq "engineering"', {"Engineering"}),
            ('id eq "00000000-0000-0000-0000-000000000021"', {"Sales"}),
            ('displayName ne "Engineering"', {"Sales", "Engine Ops"}),
            ('displayName co "Eng"', {"Engineering", "Engine Ops"}),
            ('displayName sw "Eng"', {"Engineering", "Engine Ops"}),
            ('displayName ew "eering"', {"Engineering"}),
            ('externalId eq "ext-eng"', {"Engineering"}),
            ('externalId eq "EXT-ENG"', {"Engineering"}),
            ("externalId pr", {"Engineering", "Sales", "Engine Ops"}),
            ('externalId ne "ext-eng"', {"Sales", "Engine Ops"}),
            ("displayName pr", {"Engineering", "Sales", "Engine Ops"}),
            ('not (displayName co "Eng")', {"Sales"}),
            ('displayName eq "Engineering" or displayName eq "Sales"', {"Engineering", "Sales"}),
        ],
        ids=[
            "eq",
            "eq-case-insensitive",
            "id-eq",
            "ne",
            "co",
            "sw",
            "ew",
            "externalId-eq",
            "externalId-eq-case-insensitive",
            "externalId-pr",
            "externalId-ne",
            "pr",
            "not-co",
            "or",
        ],
    )
    async def test_group_filter_matches(self, session: AsyncSession, filter_text: str, expected: set[str]) -> None:
        assert await _matched_group_names(session, filter_text) == expected


# ── CRUD wiring: the parsed expression reaches count AND page ────────


class TestCrudFilterWiring:
    async def test_list_users_applies_the_filter(self, session: AsyncSession) -> None:
        expression = parse_user_filter('userName eq "alice@example.com"')
        async with session.begin():
            items, total = await scim_list_users(session, _ORG_ID, filter_expression=expression)
        assert [account.email for account in items] == ["alice@example.com"]
        assert total == 1

    async def test_list_users_without_filter_returns_visible_set(self, session: AsyncSession) -> None:
        """FAR-3549: a SCIM-deleted membership is excluded; deactivated is visible."""
        async with session.begin():
            items, total = await scim_list_users(session, _ORG_ID)
        assert {account.email for account in items} == _VISIBLE_EMAILS
        assert total == 5
        assert "deleted@example.com" not in {account.email for account in items}

    async def test_list_users_active_filter_uses_effective_active(self, session: AsyncSession) -> None:
        """FAR-3549: active eq false matches deactivated/banned; eq true excludes them."""
        tombstoned = parse_user_filter("active eq false")
        live = parse_user_filter("active eq true")
        async with session.begin():
            inactive_items, inactive_total = await scim_list_users(session, _ORG_ID, filter_expression=tombstoned)
            active_items, active_total = await scim_list_users(session, _ORG_ID, filter_expression=live)
        assert {account.email for account in inactive_items} == _EFFECTIVELY_INACTIVE
        assert inactive_total == 2
        assert {account.email for account in active_items} == _EFFECTIVELY_ACTIVE
        assert active_total == 3

    async def test_list_users_filter_does_not_resurrect_a_tombstoned_user(self, session: AsyncSession) -> None:
        expression = parse_user_filter('userName eq "deleted@example.com"')
        async with session.begin():
            items, total = await scim_list_users(session, _ORG_ID, filter_expression=expression)
        assert not items
        assert total == 0

    async def test_list_users_filter_finds_a_deactivated_visible_user(self, session: AsyncSession) -> None:
        expression = parse_user_filter('userName eq "carol@example.com"')
        async with session.begin():
            items, total = await scim_list_users(session, _ORG_ID, filter_expression=expression)
        assert [account.email for account in items] == ["carol@example.com"]
        assert total == 1

    async def test_list_groups_applies_the_filter(self, session: AsyncSession) -> None:
        expression = parse_group_filter('displayName co "Eng"')
        async with session.begin():
            items, total = await scim_list_groups(session, _ORG_ID, filter_expression=expression)
        assert {team.name for team in items} == {"Engineering", "Engine Ops"}
        assert total == 2

    async def test_list_groups_without_filter_returns_all(self, session: AsyncSession) -> None:
        async with session.begin():
            items, total = await scim_list_groups(session, _ORG_ID)
        assert len(items) == 3
        assert total == 3

    async def test_list_users_filters_by_external_id(self, session: AsyncSession) -> None:
        expression = parse_user_filter('externalId eq "ext-alice"')
        async with session.begin():
            items, total = await scim_list_users(session, _ORG_ID, filter_expression=expression)
        assert [account.email for account in items] == ["alice@example.com"]
        assert total == 1

    async def test_list_groups_filters_by_external_id(self, session: AsyncSession) -> None:
        expression = parse_group_filter('externalId eq "ext-eng"')
        async with session.begin():
            items, total = await scim_list_groups(session, _ORG_ID, filter_expression=expression)
        assert [team.name for team in items] == ["Engineering"]
        assert total == 1
