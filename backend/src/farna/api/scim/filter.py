"""RFC 7644 SCIM filter parser and SQL compiler.

RFC 7644 section 3.4.2.2 defines a filter grammar (ABNF in section 3.4.2.2)
that provisioning clients such as Okta and Entra use on nearly every lookup:
``userName eq "bjensen@example.com"``, ``id eq "2819c223-..."``,
``displayName eq "Team" and active eq true``, and so on. A ``%whole string%``
substring search is not that grammar: it makes ``userName eq "x"`` match
nothing, so an IdP that filters at all sees an empty result and re-creates
resources.

This module implements the comparison and logical subset of the grammar:

* comparison operators ``eq``, ``ne``, ``co``, ``sw``, ``ew`` and ``pr``;
* the logical operators ``and``, ``or`` and ``not`` with parentheses;
* case-insensitive attribute names, operators and keywords;
* sub-attribute paths (``emails.value``) where the registry exposes them.

It compiles a parsed filter to a :class:`sqlalchemy.sql.ColumnElement` predicate
against a FIXED attribute allowlist — never arbitrary columns. Two properties
matter and are pinned by tests:

* **No SQL injection.** The predicate is built from SQLAlchemy column
  expressions, so every compared value is a BOUND parameter. ``co`` / ``sw`` /
  ``ew`` use SQLAlchemy's ``icontains`` / ``istartswith`` / ``iendswith`` with
  ``autoescape=True``, so the LIKE pattern is assembled by the dialect from a
  bound value and LIKE metacharacters in the input (``%``, ``_``) are escaped —
  they are matched literally, never treated as wildcards.
* **Bounded work.** Input length and expression nesting depth are capped, so a
  hostile filter cannot produce a pathological parse or a huge query.

``emails.value``
----------------
The User resource stores a multi-valued SCIM ``emails`` list on the membership
(``scim_emails``) and, only when that list has never been stored, renders the
account email as a single primary work entry. The ``emails.value`` filter
matches EVERY stored email value (case-insensitively) and falls back to the
account email only when no usable stored value exists. An explicitly unassigned
``emails`` attribute matches nothing. The JSON list is expanded per dialect:
``jsonb_array_elements`` on PostgreSQL (production) and ``json_each`` on SQLite
(test-only), so no stored entry can be silently missed.

A malformed filter, an unknown attribute or an unsupported operator raises
:class:`ScimFilterError`; the route layer converts that to a ``400`` with
``scimType: invalidFilter`` (RFC 7644 section 3.12). A bad filter never reaches
the database and never becomes a 500.

``externalId``
--------------
The client-supplied ``externalId`` is persisted per organisation on the
membership (Users) and the team (Groups), so it is filterable on both resources
using the text operators (``eq``, ``ne``, ``co``, ``sw``, ``ew``, ``pr``). It is
matched case-insensitively like the other caseExact=false string attributes.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Final

from sqlalchemy import Boolean, ColumnElement, SQLColumnExpression, Text, and_, cast, func, not_, or_, select, true
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.sql.compiler import SQLCompiler

from farna.db.models.account import Account
from farna.db.models.org_membership import OrgMembership
from farna.db.models.team import Team
from farna.scim.schema import UNASSIGNED_ACTIVE, UNASSIGNED_DISPLAY_NAME, UNASSIGNED_EMAILS

# ── Limits ───────────────────────────────────────────────────────────

#: The longest filter accepted, in characters. IdP filters are short; this is a
#: generous ceiling that still refuses a hostile payload before tokenising it.
MAX_FILTER_LENGTH: Final[int] = 1024
#: The deepest ``(``/``not`` nesting accepted. The recursion is bounded so a
#: pathological filter cannot exhaust the parser's stack.
MAX_FILTER_DEPTH: Final[int] = 16

# ── Attribute kinds ──────────────────────────────────────────────────

_KIND_TEXT: Final = "text"
_KIND_UUID: Final = "uuid"
_KIND_ACTIVE: Final = "active"

#: The operators each kind supports. ``pr`` (present) is valid for all.
_TEXT_OPERATORS: Final[frozenset[str]] = frozenset({"eq", "ne", "co", "sw", "ew", "pr"})
_SCALAR_OPERATORS: Final[frozenset[str]] = frozenset({"eq", "ne", "pr"})

#: Every operator the grammar knows. A word in operator position that is not in
#: this set is an "unsupported operator" (e.g. ``gt``), distinct from an
#: operator that is valid but not meaningful for an attribute's type.
_ALL_OPERATORS: Final[frozenset[str]] = frozenset({"eq", "ne", "co", "sw", "ew", "pr"})


class ScimFilterError(Exception):
    """A filter that is malformed, names an unknown attribute or a bad operator.

    The message is safe to return to a provisioning client as the SCIM error
    ``detail`` — it names the offending token or attribute, never an internal
    detail. The route layer maps it to ``400 scimType=invalidFilter``.
    """


# ── Attribute allowlist ──────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class _Attribute:
    """One filterable attribute: its SCIM name, kind and backing column.

    ``name`` is the canonical (cased) SCIM name used in error messages. The
    mapping key it is stored under is lower-cased, because RFC 7644 attribute
    names are case-insensitive.
    """

    name: str
    kind: str
    column: SQLColumnExpression[Any]
    unassigned_marker: str | None = None
    stored_emails: bool = False

    @property
    def operators(self) -> frozenset[str]:
        if self.kind == _KIND_TEXT:
            return _TEXT_OPERATORS
        return _SCALAR_OPERATORS


#: Users: ``userName`` (the account email), ``displayName`` (the rendered value:
#: the stored membership override when present, else the account display name,
#: excluding an explicitly unassigned marker), ``emails.value`` (every stored
#: SCIM email value, falling back to the account email only when no stored list
#: exists, excluding an explicitly unassigned marker), ``active`` (global
#: ``accounts.active`` AND a live membership, excluding an explicitly unassigned
#: marker), ``externalId`` (membership-scoped IdP identifier) and ``id``.
_USER_FILTER_ATTRIBUTES: Mapping[str, _Attribute] = MappingProxyType(
    {
        "username": _Attribute("userName", _KIND_TEXT, Account.email),
        "displayname": _Attribute(
            "displayName",
            _KIND_TEXT,
            func.coalesce(OrgMembership.scim_display_name, Account.display_name),
            unassigned_marker=UNASSIGNED_DISPLAY_NAME,
        ),
        "emails.value": _Attribute(
            "emails.value",
            _KIND_TEXT,
            Account.email,
            unassigned_marker=UNASSIGNED_EMAILS,
            stored_emails=True,
        ),
        "active": _Attribute("active", _KIND_ACTIVE, OrgMembership.deactivated_at, unassigned_marker=UNASSIGNED_ACTIVE),
        "externalid": _Attribute("externalId", _KIND_TEXT, OrgMembership.scim_external_id),
        "id": _Attribute("id", _KIND_UUID, Account.id),
    }
)

#: Groups: ``displayName`` (the team name), ``externalId`` (the IdP identifier)
#: and ``id``.
_GROUP_FILTER_ATTRIBUTES: Mapping[str, _Attribute] = MappingProxyType(
    {
        "displayname": _Attribute("displayName", _KIND_TEXT, Team.name),
        "externalid": _Attribute("externalId", _KIND_TEXT, Team.scim_external_id),
        "id": _Attribute("id", _KIND_UUID, Team.id),
    }
)


# ── Public entry points ──────────────────────────────────────────────


def parse_user_filter(raw: str) -> ColumnElement[bool]:
    """Parse an RFC 7644 filter for the User resource into a SQL predicate."""
    return _parse(raw, _USER_FILTER_ATTRIBUTES)


def parse_group_filter(raw: str) -> ColumnElement[bool]:
    """Parse an RFC 7644 filter for the Group resource into a SQL predicate."""
    return _parse(raw, _GROUP_FILTER_ATTRIBUTES)


def _parse(raw: str, attributes: Mapping[str, _Attribute]) -> ColumnElement[bool]:
    if len(raw) > MAX_FILTER_LENGTH:
        raise ScimFilterError(f"The filter exceeds the maximum length of {MAX_FILTER_LENGTH} characters")
    return _Parser(_tokenize(raw), attributes).parse()


# ── Tokeniser ────────────────────────────────────────────────────────

_KIND_LPAREN: Final = "("
_KIND_RPAREN: Final = ")"
_KIND_WORD: Final = "word"
_KIND_STRING: Final = "string"

#: Characters a bare word (attribute path, operator or keyword) may contain. A
#: word is a run of these; anything else is punctuation or an error.
_WORD_CHARS: Final[frozenset[str]] = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_$-.")

#: JSON string escapes RFC 7644 values may carry (section 3.4.2.2 refers to the
#: JSON string syntax). An unknown escape keeps the escaped character literally.
_SIMPLE_ESCAPES: Mapping[str, str] = MappingProxyType(
    {
        '"': '"',
        "\\": "\\",
        "/": "/",
        "b": "\b",
        "f": "\f",
        "n": "\n",
        "r": "\r",
        "t": "\t",
    }
)


@dataclass(frozen=True, slots=True)
class _Token:
    kind: str
    value: str
    position: int


def _tokenize(raw: str) -> list[_Token]:
    tokens: list[_Token] = []
    index = 0
    length = len(raw)
    while index < length:
        char = raw[index]
        if char.isspace():
            index += 1
            continue
        if char == "(":
            tokens.append(_Token(_KIND_LPAREN, char, index))
            index += 1
            continue
        if char == ")":
            tokens.append(_Token(_KIND_RPAREN, char, index))
            index += 1
            continue
        if char == '"':
            value, index = _read_quoted(raw, index)
            tokens.append(_Token(_KIND_STRING, value, index))
            continue
        if char in _WORD_CHARS:
            start = index
            while index < length and raw[index] in _WORD_CHARS:
                index += 1
            tokens.append(_Token(_KIND_WORD, raw[start:index], start))
            continue
        raise ScimFilterError(f"Unexpected character {char!r} in the filter at position {index}")
    return tokens


def _read_quoted(raw: str, start: int) -> tuple[str, int]:
    """Read a double-quoted string starting at *start*; return (value, next index)."""
    chars: list[str] = []
    index = start + 1
    length = len(raw)
    while index < length:
        char = raw[index]
        if char == "\\":
            index = _read_escape(raw, index, chars)
            continue
        if char == "\x00":
            raise ScimFilterError("NUL characters are not allowed in the filter")
        if char == '"':
            return "".join(chars), index + 1
        chars.append(char)
        index += 1
    raise ScimFilterError("Unterminated string literal in the filter")


def _read_escape(raw: str, index: int, chars: list[str]) -> int:
    """Decode one JSON string escape at *index* into *chars*; return the next index."""
    if index + 1 >= len(raw):
        raise ScimFilterError("Unterminated escape sequence in the filter")
    marker = raw[index + 1]
    if marker == "u":
        return _read_unicode_escape(raw, index, chars)
    chars.append(_SIMPLE_ESCAPES.get(marker, marker))
    return index + 2


def _read_hex_quad(raw: str, start: int) -> int:
    """Parse four hex digits at *start*, or raise :class:`ScimFilterError`."""
    digits = raw[start : start + 4]
    if len(digits) != 4 or any(digit not in "0123456789abcdefABCDEF" for digit in digits):
        raise ScimFilterError("Invalid \\u escape in the filter")
    return int(digits, 16)


def _read_unicode_escape(raw: str, index: int, chars: list[str]) -> int:
    """Decode a ``\\uXXXX`` escape at *index* into *chars*; return the next index.

    JSON strings encode characters outside the BMP as a UTF-16 surrogate pair
    (``\\ud83d\\ude00``); a pair is combined into its single code point. A lone
    surrogate or an escaped NUL is rejected: neither can be encoded for
    PostgreSQL, so accepting one would turn a bad filter into a 500 instead of
    the 400 ``invalidFilter`` this module promises.
    """
    code_point = _read_hex_quad(raw, index + 2)
    if code_point == 0:
        raise ScimFilterError("NUL escapes are not allowed in the filter")
    if 0xDC00 <= code_point <= 0xDFFF:
        raise ScimFilterError("Unpaired low surrogate escape in the filter")
    if 0xD800 <= code_point <= 0xDBFF:
        if raw[index + 6 : index + 8] != "\\u":
            raise ScimFilterError("Unpaired high surrogate escape in the filter")
        low = _read_hex_quad(raw, index + 8)
        if not 0xDC00 <= low <= 0xDFFF:
            raise ScimFilterError("Unpaired high surrogate escape in the filter")
        code_point = 0x10000 + ((code_point - 0xD800) << 10) + (low - 0xDC00)
        chars.append(chr(code_point))
        return index + 12
    chars.append(chr(code_point))
    return index + 6


# ── Parser ───────────────────────────────────────────────────────────


class _Parser:
    """Recursive-descent parser over the token stream, compiling as it parses.

    The AST is never materialised: each rule returns the SQLAlchemy boolean
    expression for the sub-filter it consumed. Precedence matches RFC 7644
    (``not`` > ``and`` > ``or``), and parentheses override it.
    """

    def __init__(self, tokens: list[_Token], attributes: Mapping[str, _Attribute]) -> None:
        self._tokens = tokens
        self._attributes = attributes
        self._index = 0
        self._depth = 0

    def parse(self) -> ColumnElement[bool]:
        if not self._tokens:
            raise ScimFilterError("The filter is empty")
        expression = self._parse_or()
        if self._index != len(self._tokens):
            token = self._tokens[self._index]
            raise ScimFilterError(f"Unexpected {token.value!r} in the filter at position {token.position}")
        return expression

    # -- logical rules -------------------------------------------------

    def _parse_or(self) -> ColumnElement[bool]:
        expression = self._parse_and()
        while self._peek_keyword() == "or":
            self._advance()
            expression = or_(expression, self._parse_and())
        return expression

    def _parse_and(self) -> ColumnElement[bool]:
        expression = self._parse_not()
        while self._peek_keyword() == "and":
            self._advance()
            expression = and_(expression, self._parse_not())
        return expression

    def _parse_not(self) -> ColumnElement[bool]:
        if self._peek_keyword() != "not":
            return self._parse_primary()
        self._enter()
        self._advance()
        operand = self._parse_not()
        self._leave()
        return not_(operand)

    def _parse_primary(self) -> ColumnElement[bool]:
        if self._peek_kind() == _KIND_LPAREN:
            self._enter()
            self._advance()
            expression = self._parse_or()
            self._expect(_KIND_RPAREN, "Expected ')' to close a parenthesised filter")
            self._leave()
            return expression
        return self._parse_attribute_expression()

    # -- comparison rule ----------------------------------------------

    def _parse_attribute_expression(self) -> ColumnElement[bool]:
        attribute = self._resolve(self._expect(_KIND_WORD, "Expected an attribute name").value)
        operator = self._expect(_KIND_WORD, f"Expected a comparison operator after '{attribute.name}'").value.lower()
        if operator not in _ALL_OPERATORS:
            raise ScimFilterError(f"Unsupported filter operator '{operator}'")
        if operator not in attribute.operators:
            raise ScimFilterError(f"Operator '{operator}' is not supported for the attribute '{attribute.name}'")
        if operator == "pr":
            return _present(attribute)
        return _build_predicate(attribute, operator, self._parse_value())

    def _parse_value(self) -> str | bool:
        token = self._peek()
        if token is None:
            raise ScimFilterError("Expected a comparison value at the end of the filter")
        if token.kind == _KIND_STRING:
            self._advance()
            return token.value
        if token.kind == _KIND_WORD and token.value.lower() in {"true", "false"}:
            self._advance()
            return token.value.lower() == "true"
        raise ScimFilterError(f"Expected a quoted string or a boolean value, found {token.value!r}")

    def _resolve(self, path: str) -> _Attribute:
        lowered = path.lower()
        attribute = self._attributes.get(lowered)
        if attribute is not None:
            return attribute
        raise ScimFilterError(f"Unknown filter attribute '{path}'")

    # -- token helpers -------------------------------------------------

    def _peek(self) -> _Token | None:
        if self._index < len(self._tokens):
            return self._tokens[self._index]
        return None

    def _peek_kind(self) -> str | None:
        token = self._peek()
        return token.kind if token is not None else None

    def _peek_keyword(self) -> str | None:
        token = self._peek()
        if token is not None and token.kind == _KIND_WORD:
            return token.value.lower()
        return None

    def _advance(self) -> None:
        self._index += 1

    def _expect(self, kind: str, message: str) -> _Token:
        token = self._peek()
        if token is None or token.kind != kind:
            raise ScimFilterError(message)
        self._index += 1
        return token

    def _enter(self) -> None:
        self._depth += 1
        if self._depth > MAX_FILTER_DEPTH:
            raise ScimFilterError(f"The filter is nested deeper than the maximum of {MAX_FILTER_DEPTH}")

    def _leave(self) -> None:
        self._depth -= 1


# ── SQL compilation ──────────────────────────────────────────────────


def _build_predicate(attribute: _Attribute, operator: str, value: str | bool) -> ColumnElement[bool]:
    if attribute.kind == _KIND_ACTIVE:
        return _active_predicate(attribute, operator, _coerce_bool(value, attribute.name))
    if attribute.kind == _KIND_UUID:
        return _uuid_predicate(attribute, operator, _coerce_uuid(value, attribute.name))
    return _text_predicate(attribute, operator, _coerce_text(value))


def _unassigned_marker_predicate(marker: str) -> ColumnElement[bool]:
    return func.coalesce(cast(OrgMembership.scim_unassigned, Text), "").like(f'%"{marker}"%')


def _guarded_by_unassigned(attribute: _Attribute, predicate: ColumnElement[bool]) -> ColumnElement[bool]:
    marker = attribute.unassigned_marker
    if marker is None:
        return predicate
    return and_(not_(_unassigned_marker_predicate(marker)), predicate)


def _present(attribute: _Attribute) -> ColumnElement[bool]:
    if attribute.kind == _KIND_ACTIVE:
        # ``active`` is present for every listed membership except one that
        # explicitly unassigned it.
        predicate: ColumnElement[bool] = true()
    elif attribute.stored_emails:
        predicate = _emails_predicate(attribute, "pr", "")
    elif attribute.kind == _KIND_TEXT:
        # RFC 7644 ``pr`` means "not null AND not empty".
        predicate = _column_text_predicate(attribute.column, "pr", "")
    else:
        predicate = attribute.column.is_not(None)
    return _guarded_by_unassigned(attribute, predicate)


def _text_predicate(attribute: _Attribute, operator: str, value: str) -> ColumnElement[bool]:
    if attribute.stored_emails:
        return _guarded_by_unassigned(attribute, _emails_predicate(attribute, operator, value))
    return _guarded_by_unassigned(attribute, _column_text_predicate(attribute.column, operator, value))


def _column_text_predicate(column: SQLColumnExpression[Any], operator: str, value: str) -> ColumnElement[bool]:
    lowered = value.lower()
    if operator == "pr":
        return and_(column.is_not(None), column != "")
    if operator == "eq":
        # caseExact=false for the string attributes in the allowlist, so equality
        # is case-insensitive; ``lower()`` keeps ``%``/``_`` as literal data.
        return func.lower(column) == lowered
    if operator == "ne":
        # ``<>`` follows SQL three-valued logic: a NULL column value yields
        # UNKNOWN and is excluded, not returned by ``ne``. This is intentional;
        # the allowlisted text columns are NOT NULL today, and if one becomes
        # nullable (for example a service account's NULL email) this choice is
        # pinned by test_ne_excludes_null_rows rather than changing silently.
        return func.lower(column) != lowered
    if operator == "co":
        return column.icontains(value, autoescape=True)
    if operator == "sw":
        return column.istartswith(value, autoescape=True)
    return column.iendswith(value, autoescape=True)


def _emails_predicate(attribute: _Attribute, operator: str, value: str) -> ColumnElement[bool]:
    """Match every stored SCIM email value, falling back only when none is stored.

    ``scim_emails`` is the rendered source of truth when it carries at least one
    usable entry (an object whose ``value`` is a non-blank string); a never
    stored (or unusable) list falls back to the account email, exactly as the
    User renderer does. Each comparison is over the set of rendered values, so
    a multi-valued match is "any value satisfies the comparison" (RFC 7644
    section 3.4.2.2), including ``ne`` (any value differs) and ``pr`` (any value
    is present).
    """
    stored = _StoredEmailsMatch(operator, value)
    has_stored = _StoredEmailsMatch("pr", "")
    fallback = _column_text_predicate(attribute.column, operator, value)
    return or_(stored, and_(not_(has_stored), fallback))


class _StoredEmailsMatch(ColumnElement[bool]):
    """SQL predicate over the JSON email list, compiled per dialect.

    PostgreSQL reads the ``jsonb`` list with ``jsonb_array_elements`` and
    ``->>``; SQLite (test-only) reads the generic JSON list with ``json_each``
    and ``json_extract``. The two branches produce the same predicate so the
    SQLite and real-Postgres suites exercise the same semantics.
    """

    inherit_cache = False
    type = Boolean()

    def __init__(self, operator: str, value: str) -> None:
        super().__init__()
        self.operator = operator
        self.value = value


def _stored_emails_exists(operator: str, value: str, dialect: str) -> ColumnElement[bool]:
    """Build the correlated EXISTS over the stored email list for *dialect*."""
    column = OrgMembership.scim_emails
    if dialect == "postgresql":
        refs: Any = func.jsonb_array_elements(column).table_valued("value")
        element: Any = refs.c.value
        raw: Any = element.op("->>")("value")
        is_text: ColumnElement[bool] = func.jsonb_typeof(element.op("->")("value")) == "string"
    else:
        refs = func.json_each(column).table_valued("value")
        element = refs.c.value
        raw = func.json_extract(element, "$.value")
        is_text = func.json_type(element, "$.value") == "text"
    usable: ColumnElement[bool] = and_(is_text, raw.is_not(None), func.trim(raw) != "")
    lowered = func.lower(raw)
    if operator == "pr":
        match = usable
    elif operator == "eq":
        match = and_(usable, lowered == value.lower())
    elif operator == "ne":
        match = and_(usable, lowered != value.lower())
    elif operator == "co":
        match = and_(usable, lowered.contains(value.lower(), autoescape=True))
    elif operator == "sw":
        match = and_(usable, lowered.startswith(value.lower(), autoescape=True))
    else:
        match = and_(usable, lowered.endswith(value.lower(), autoescape=True))
    return select(1).select_from(refs).where(match).correlate(OrgMembership).exists()


@compiles(_StoredEmailsMatch, "postgresql")
def _compile_stored_emails_postgresql(element: _StoredEmailsMatch, compiler: SQLCompiler, **kw: Any) -> str:
    return compiler.process(_stored_emails_exists(element.operator, element.value, "postgresql"), **kw)


@compiles(_StoredEmailsMatch, "sqlite")
def _compile_stored_emails_sqlite(element: _StoredEmailsMatch, compiler: SQLCompiler, **kw: Any) -> str:
    return compiler.process(_stored_emails_exists(element.operator, element.value, "sqlite"), **kw)


@compiles(_StoredEmailsMatch)
def _compile_stored_emails_default(element: _StoredEmailsMatch, compiler: SQLCompiler, **kw: Any) -> str:
    # The dialect-less compiler (``str(expression)``) renders the production
    # PostgreSQL form; real execution always selects the bound dialect above.
    return compiler.process(_stored_emails_exists(element.operator, element.value, "postgresql"), **kw)


def _uuid_predicate(attribute: _Attribute, operator: str, value: uuid.UUID) -> ColumnElement[bool]:
    if operator == "eq":
        return attribute.column == value
    return attribute.column != value


def _active_predicate(attribute: _Attribute, operator: str, wanted: bool) -> ColumnElement[bool]:
    is_active = wanted if operator == "eq" else not wanted
    live = and_(
        Account.active.is_(True),
        OrgMembership.deactivated_at.is_(None),
    )
    predicate: ColumnElement[bool] = live if is_active else not_(live)
    return _guarded_by_unassigned(attribute, predicate)


# ── Value coercion ───────────────────────────────────────────────────


def _coerce_text(value: str | bool) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return value


def _coerce_bool(value: str | bool, name: str) -> bool:
    if isinstance(value, bool):
        return value
    text = value.strip().lower()
    if text == "true":
        return True
    if text == "false":
        return False
    raise ScimFilterError(f"The attribute '{name}' requires a boolean value (true or false)")


def _coerce_uuid(value: str | bool, name: str) -> uuid.UUID:
    if isinstance(value, bool):
        raise ScimFilterError(f"The attribute '{name}' requires a UUID string value")
    try:
        return uuid.UUID(value)
    except ValueError:
        raise ScimFilterError(f"The attribute '{name}' requires a valid UUID value") from None


__all__ = [
    "MAX_FILTER_DEPTH",
    "MAX_FILTER_LENGTH",
    "ScimFilterError",
    "parse_group_filter",
    "parse_user_filter",
]
