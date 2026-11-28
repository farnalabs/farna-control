"""Validation for user-supplied pagination query parameters (FAR-2860).

A pagination cursor and a page number are caller-controlled input. A cursor the
keyset paginator cannot decode used to escape as an uncaught ``ValueError`` and
reach the generic 500 backstop, and a page number large enough that
``(page - 1) * page_size`` overflows a 64-bit offset reached the database and
surfaced as a 503 "database unavailable" — an outage-shaped answer to a bad
request. Both are request errors and both are answered here with a typed 400
that names the offending field, before any query runs.

The wire shape is the repository's RFC 9457 problem object with the route's
machine-readable ``error`` code carried in ``code`` (see
``farna.api.models.problem``), so a client can branch on the code instead of
the English detail.
"""

from fastapi import HTTPException, status

#: Highest accepted ``page``. PostgreSQL's ``int4`` upper bound: the product's
#: only runtime database stores a page offset in a 64-bit integer, and any
#: ``page <= 2 147 483 647`` with ``page_size <= 100`` keeps
#: ``(page - 1) * page_size`` far inside that range, so the offset can never
#: overflow at the database. A larger page is not a bigger result set — the
#: table cannot have that many pages — it is a bad request.
MAX_PAGE = 2_147_483_647

PAGE_OUT_OF_RANGE_CODE = "page_out_of_range"
INVALID_CURSOR_CODE = "invalid_cursor"

#: The refusal text :class:`farna.db.crud.pagination.CursorPaginator` raises for
#: a cursor it cannot decode (``decode_cursor``) and for a well-formed cursor
#: whose value cannot be compared against the sort column
#: (``_validate_cursor_value_type``). Both are cursor faults, and matching the
#: text is what lets the route map them without also turning every unrelated
#: ``ValueError`` from the CRUD layer into a client error.
CURSOR_REFUSAL_TEXT = "Invalid cursor value"

_MSG_CURSOR = "cursor: not a valid pagination cursor; omit it to list from the first page"


def validate_page(page: int) -> None:
    """Raise a typed 400 when *page* is above :data:`MAX_PAGE`.

    Called by a list route before it opens a transaction, so an out-of-range
    page can never reach the database.
    """
    if page > MAX_PAGE:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "error": PAGE_OUT_OF_RANGE_CODE,
                "detail": f"page: must be between 1 and {MAX_PAGE} (received {page})",
            },
        )


def invalid_cursor_http_exception(exc: ValueError) -> HTTPException | None:
    """Return the typed 400 for a paginator cursor refusal, else ``None``.

    Returns ``None`` for any other ``ValueError`` so the caller re-raises it and
    an unrelated CRUD fault keeps its existing (5xx) handling — only a supplied
    cursor that the keyset paginator rejects becomes a client error.
    """
    if str(exc) != CURSOR_REFUSAL_TEXT:
        return None
    return HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail={"error": INVALID_CURSOR_CODE, "detail": _MSG_CURSOR},
    )
