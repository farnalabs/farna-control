"""Validation for user-supplied pagination query parameters (FAR-2860).

A pagination cursor and a page number are caller-controlled input. A cursor the
keyset paginator cannot decode used to escape as an uncaught ``ValueError`` and
reach the generic 500 backstop, and a page number large enough that
``(page - 1) * page_size`` overflows the database's 64-bit offset was sent to
Postgres and surfaced as a 503 "database unavailable" - an outage-shaped answer
to a bad request. Both are request errors and both are answered here, before
any query runs, with a typed 422 that names the offending field.

Status-code decision - 422, not 400 (FAR-2860 reconciliation)
-------------------------------------------------------------
Both branches that fixed these defects disagreed here; this module is the one
resolution. ``422 Unprocessable Content`` is used for a malformed cursor and for
an out-of-range page because:

* the RC fuzz policy allows an authenticated 422 as the expected answer to bad
  input and records every other 4xx as a finding, so a 400 would convert a
  fixed defect back into a finding on the next fuzz leg; and
* 422 is FastAPI's convention for a request whose shape parsed but whose value
  failed validation, which is exactly this - ``page`` is a valid int and
  ``cursor`` is a valid string, it is their *values* that are unacceptable.

400 Bad Request is a defensible alternative for an undecodable cursor, so the
choice is recorded here and on FAR-2860 rather than left implicit.

The wire shape is the repository's RFC 9457 problem object with the route's
machine-readable ``error`` code carried in ``code`` (see
``farna.api.models.problem``), so a client can branch on the code instead of
the English detail. One implementation serves every list route: do not add a
second per-route ``except ValueError`` mapping, and do not add a per-route
bounds check for ``page`` - route a page bound through :func:`validate_page`.

``offset`` pagination is the boundary declaration, not another validator. Because
a caller-controlled ``offset`` is bound straight into the SQL ``OFFSET``, every
list route that accepts one bounds it at the request boundary with
``Query(ge=0, le=MAX_PAGE)`` - the same int64-safe ceiling - so an above-int64
value is a typed 422 before any query runs instead of reaching the database and
surfacing as a 503.
"""

from fastapi import HTTPException, status

#: Highest accepted ``page``. PostgreSQL's ``int4`` upper bound: any
#: ``page <= 2 147 483 647`` with ``page_size <= 100`` keeps
#: ``(page - 1) * page_size`` (<= ~2.1e11) far inside the 64-bit ``OFFSET``
#: range, so the offset can never overflow at the database. A larger page is
#: not a bigger result set - the table cannot have that many pages - it is a
#: bad request.
MAX_PAGE = 2_147_483_647

PAGE_OUT_OF_RANGE_CODE = "page_out_of_range"
INVALID_CURSOR_CODE = "invalid_cursor"

#: The refusal text :class:`farna.db.crud.pagination.CursorPaginator` raises for
#: a cursor it cannot decode (``decode_cursor``) and for a well-formed cursor
#: whose value cannot be compared against the sort column
#: (``_validate_cursor_value_type``). Both are cursor faults, and matching the
#: text is what lets a route map them without also turning every unrelated
#: ``ValueError`` from the CRUD layer into a client error.
CURSOR_REFUSAL_TEXT = "Invalid cursor value"

#: ``Invalid cursor`` is kept as the prefix because it is the wording the
#: existing runs route already returns and the RC fuzz report quoted.
_MSG_CURSOR = "Invalid cursor: the pagination cursor could not be decoded; omit it to list from the first page"


def validate_page(page: int) -> None:
    """Raise a typed 422 when *page* is above :data:`MAX_PAGE`.

    Called by a list route before it opens a transaction, so an out-of-range
    page can never reach the database.
    """
    if page > MAX_PAGE:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={
                "error": PAGE_OUT_OF_RANGE_CODE,
                "detail": f"page: must be between 1 and {MAX_PAGE} (received {page})",
            },
        )


def invalid_cursor_http_exception(exc: ValueError, *, cursor_supplied: bool) -> HTTPException | None:
    """Return the typed 422 for a paginator cursor refusal, else ``None``.

    Returns ``None`` unless a cursor was actually supplied AND the paginator
    raised its own refusal text, so the caller re-raises and an unrelated CRUD
    fault keeps its existing (5xx) handling - only a supplied cursor that the
    keyset paginator rejects becomes a client error.
    """
    if not cursor_supplied or str(exc) != CURSOR_REFUSAL_TEXT:
        return None
    return HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        detail={"error": INVALID_CURSOR_CODE, "detail": _MSG_CURSOR},
    )
