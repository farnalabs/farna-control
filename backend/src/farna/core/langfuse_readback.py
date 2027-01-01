"""Langfuse read-back verification for run trace references.

A harness-reported trace reference stays ``session_seen``/``configured`` until
Farna confirms it against the Langfuse read API. This module owns that
verification: one bounded read per ref, a pure state-transition function, and a
periodic per-organisation sweep wired into the 60s system reconcile.

Read contract (Langfuse v4): events-only deployments no longer serve
``GET /api/public/traces`` (it 404s). The read API is
``GET /api/public/v2/observations`` with a required ``fromStartTime``. Auth is
HTTP Basic with the project public key as username and the secret key as
password. The v4 observations query has no ``tags`` query parameter: when the
observed session id is known the request filters with ``sessionId=<id>``;
otherwise it filters with the structured ``filter`` array (``column: "tags"``,
``type: "arrayOptions"``, ``operator: "any of"``, value ``[run_tag]``). ``tags``
is only included in the ``trace_context`` field group, so each request asks for
``fields=core,basic,trace_context``. Public read endpoints can lag the write
path by roughly ten minutes, which is why a ref is never declared ``absent``
until the grace window has elapsed.

State transitions (pure: :func:`apply_readback_outcome`):

* a read-back **match** -> ``confirmed`` with ``confirmed_at`` (an existing
  confirmation timestamp is preserved while the ref stays confirmed; a stale
  ref that matches again is re-confirmed with a fresh timestamp);
* a **transient** error (timeout, non-2xx, malformed payload, an empty page
  that still carries a pagination cursor, refused client) -> ``pending`` for an
  unverified ref, unchanged for a settled one (a read outage never erases a
  confirmation);
* **no match** within the grace window -> ``pending``; past the grace window ->
  ``absent``; a previously confirmed ref that misses -> ``stale``.

No read credential configured means the sweep does nothing for that
organisation and every existing status is unchanged: verification never
upgrades a ref without an actual read-back.

Pacing uses the row's existing ``updated_at`` column as the last-checked
timestamp: the sweep stamps it on every read (status change or not). An
unverified ref (``configured``/``session_seen``/``pending``) is re-read once its
``updated_at`` is older than :data:`RECHECK_INTERVAL_SECONDS`; a settled
re-checkable ref (``confirmed``/``stale``) is re-audited once its ``updated_at``
is older than :data:`CONFIRMED_RECHECK_INTERVAL_SECONDS`, so the stale
downgrade is a slow audit rather than a permanent short-interval poll of every
historic confirmation. ``absent`` is settled and ``unverifiable`` has no read
target. No schema change is required.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any, Final, cast

import httpx
from sqlalchemy import and_, or_, select, update

from farna.core.secrets_backend import CredentialReferenceError, create_secrets_backend, is_secret_ref, resolve_credential
from farna.core.ssrf import pinned_async_client
from farna.db.background import background_session
from farna.db.models.organisation import Organisation
from farna.db.models.run_trace_ref import (
    TRACE_PROVIDER_LANGFUSE,
    TRACE_STATUS_ABSENT,
    TRACE_STATUS_CONFIGURED,
    TRACE_STATUS_CONFIRMED,
    TRACE_STATUS_LADDER,
    TRACE_STATUS_PENDING,
    TRACE_STATUS_SESSION_SEEN,
    TRACE_STATUS_STALE,
    TRACE_STATUS_UNVERIFIABLE,
    RunTraceRef,
)

_log = logging.getLogger(__name__)

OBSERVATIONS_PATH: Final[str] = "/api/public/v2/observations"

#: Langfuse's public read API can lag the write path by ~10 minutes, so a
#: never-seen trace is only declared ``absent`` once this window has passed.
GRACE_WINDOW_SECONDS: Final[int] = 600

#: Minimum spacing between two read-backs of the same unverified ref.
RECHECK_INTERVAL_SECONDS: Final[int] = 300

#: Slower re-audit cadence for a ref that already settled as confirmed/stale, so
#: the sweep never polls every historic confirmation every five minutes.
CONFIRMED_RECHECK_INTERVAL_SECONDS: Final[int] = 24 * 3600

#: Read window relative to the ref's creation time. A run parked in HITL can
#: dispatch its node days before the ref row is recorded at run finalise, so
#: the window must span the run lifetime, not only its final hours. The filters
#: (unique session id or run tag) cannot false-match an older trace, so the
#: window is set to the typical Langfuse retention period.
READBACK_LOOKBACK_SECONDS: Final[int] = 30 * 24 * 3600

#: Bounded response body and per-request timeout.
MAX_RESPONSE_BYTES: Final[int] = 2 * 1024 * 1024
OBSERVATIONS_TIMEOUT: Final[httpx.Timeout] = httpx.Timeout(10.0, connect=5.0)

#: Bounded per-tick work for the sweep inside the 60s reconcile.
MAX_REFS_PER_ORG_PER_TICK: Final[int] = 50
SWEEP_BUDGET_SECONDS: Final[float] = 15.0

#: Field groups requested from the v4 observations endpoint. ``tags`` is only
#: returned in the ``trace_context`` group; ``sessionId`` is in ``basic``.
OBSERVATIONS_FIELDS: Final[str] = "core,basic,trace_context"

#: Unverified statuses: re-read at :data:`RECHECK_INTERVAL_SECONDS`.
UNVERIFIED_STATUSES: Final[tuple[str, ...]] = (
    TRACE_STATUS_CONFIGURED,
    TRACE_STATUS_SESSION_SEEN,
    TRACE_STATUS_PENDING,
)

#: Settled re-checkable statuses: re-audited at the slower cadence.
SETTLED_RECHECK_STATUSES: Final[tuple[str, ...]] = (
    TRACE_STATUS_CONFIRMED,
    TRACE_STATUS_STALE,
)

#: Statuses a transient read failure must never move: ``absent`` is settled
#: (no late re-open) and a confirmed/stale ref keeps its standing through an
#: outage.
_SETTLED_STATUSES: Final[frozenset[str]] = frozenset(
    {
        TRACE_STATUS_CONFIRMED,
        TRACE_STATUS_STALE,
        TRACE_STATUS_ABSENT,
    },
)

__all__ = [
    "CONFIRMED_RECHECK_INTERVAL_SECONDS",
    "GRACE_WINDOW_SECONDS",
    "OBSERVATIONS_FIELDS",
    "OBSERVATIONS_PATH",
    "READBACK_LOOKBACK_SECONDS",
    "RECHECK_INTERVAL_SECONDS",
    "UNVERIFIED_STATUSES",
    "LangfuseReadCredentials",
    "ReadbackOutcome",
    "apply_readback_outcome",
    "fetch_trace_observations",
    "resolve_org_read_credentials",
    "verify_trace_refs_sweep",
]


class ReadbackOutcome(StrEnum):
    """Result of one bounded observations read-back."""

    MATCH = "match"
    NO_MATCH = "no_match"
    TRANSIENT_ERROR = "transient_error"


@dataclass(frozen=True)
class LangfuseReadCredentials:
    """Resolved Langfuse read credentials for one organisation.

    ``public_key`` / ``secret_key`` use ``repr=False`` so an accidental log or
    traceback formatting never embeds a credential.
    """

    host: str | None
    public_key: str = field(repr=False)
    secret_key: str = field(repr=False)


@dataclass(frozen=True)
class _RefSnapshot:
    ref_id: uuid.UUID
    host: str | None
    run_tag: str
    session_id: str | None
    status: str
    confirmed_at: datetime | None
    created_at: datetime | None


@dataclass(frozen=True)
class _PlannedUpdate:
    ref_id: uuid.UUID
    previous_status: str
    status: str
    confirmed_at: datetime | None


def _ensure_aware(value: datetime | None) -> datetime:
    if value is None:
        return datetime.now(UTC)
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value


def _iso_utc(value: datetime) -> str:
    return _ensure_aware(value).astimezone(UTC).isoformat().replace("+00:00", "Z")


def apply_readback_outcome(
    *,
    current_status: str,
    confirmed_at: datetime | None,
    outcome: ReadbackOutcome,
    ref_created_at: datetime | None,
    now: datetime,
    grace_window_seconds: int = GRACE_WINDOW_SECONDS,
) -> tuple[str, datetime | None]:
    """Pure state transition for one trace ref given one read-back outcome.

    Returns ``(status, confirmed_at)``. Only a :attr:`ReadbackOutcome.MATCH`
    can move a ref to ``confirmed``; a transient error never settles a ref and
    never downgrades a previously confirmed/stale/absent one. A no-match before
    the grace window keeps the ref ``pending``; past the window an unconfirmed
    ref becomes ``absent`` and a previously confirmed ref becomes ``stale``.
    """
    if current_status not in TRACE_STATUS_LADDER or current_status == TRACE_STATUS_UNVERIFIABLE:
        # Unverifiable (or an unknown state) is never rewritten by a read-back.
        return current_status, confirmed_at
    if outcome is ReadbackOutcome.MATCH:
        if current_status == TRACE_STATUS_CONFIRMED and confirmed_at is not None:
            return TRACE_STATUS_CONFIRMED, confirmed_at
        return TRACE_STATUS_CONFIRMED, _ensure_aware(now)
    if outcome is ReadbackOutcome.TRANSIENT_ERROR:
        if current_status in _SETTLED_STATUSES:
            return current_status, confirmed_at
        return TRACE_STATUS_PENDING, confirmed_at
    # NO_MATCH
    if current_status == TRACE_STATUS_CONFIRMED:
        return TRACE_STATUS_STALE, confirmed_at
    if current_status in {TRACE_STATUS_STALE, TRACE_STATUS_ABSENT}:
        return current_status, confirmed_at
    age_seconds = (_ensure_aware(now) - _ensure_aware(ref_created_at)).total_seconds()
    if age_seconds < grace_window_seconds:
        return TRACE_STATUS_PENDING, confirmed_at
    return TRACE_STATUS_ABSENT, confirmed_at


def _observation_matches(items: list[dict[str, Any]], *, session_id: str | None, run_tag: str) -> bool:
    """Whether the returned observations confirm the reference.

    When the observed session id is known a match requires an observation whose
    ``sessionId`` equals it. Otherwise a match requires an observation whose
    ``tags`` list carries the ref's run tag: an observation with no tags (or
    unrelated tags) is never a match.
    """
    if not items:
        return False
    if session_id is not None:
        return any(item.get("sessionId") == session_id for item in items)
    for item in items:
        tags = item.get("tags")
        if isinstance(tags, list) and run_tag in tags:
            return True
    return False


def _run_tag_filter(run_tag: str) -> str:
    """The Langfuse v4 structured ``filter`` condition selecting one run tag.

    The v4 observations endpoint has no ``tags`` query parameter; tag filtering
    is an ``arrayOptions`` condition on the ``tags`` column (an alias for the
    parent trace's tags, denormalised onto each observation).
    """
    condition = [
        {
            "type": "arrayOptions",
            "column": "tags",
            "operator": "any of",
            "value": [run_tag],
        }
    ]
    return json.dumps(condition, separators=(",", ":"))


def _observations_params(*, from_start_time: datetime, run_tag: str, session_id: str | None) -> dict[str, str]:
    params: dict[str, str] = {
        "fromStartTime": _iso_utc(from_start_time),
        "fields": OBSERVATIONS_FIELDS,
    }
    if session_id:
        params["sessionId"] = session_id
    else:
        params["filter"] = _run_tag_filter(run_tag)
    return params


def _has_pagination_cursor(payload: dict[str, Any]) -> bool:
    meta = payload.get("meta")
    return isinstance(meta, dict) and isinstance(meta.get("cursor"), str) and bool(meta["cursor"])


async def _open_readback_client(factory: Callable[..., Any], url: str) -> httpx.AsyncClient | None:
    """Build the pinned outbound client, or ``None`` when it cannot be built."""
    try:
        return cast("httpx.AsyncClient", await factory(url))
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        _log.warning(
            "trace_readback.client_unavailable",
            extra={"error_type": type(exc).__name__},
        )
        return None


async def _read_bounded_body(response: httpx.Response) -> bytes | None:
    """Stream the response body, returning ``None`` once it exceeds the bound."""
    body = bytearray()
    async for chunk in response.aiter_bytes():
        body.extend(chunk)
        if len(body) > MAX_RESPONSE_BYTES:
            return None
    return bytes(body)


def _interpret_observations_body(body: bytes, *, session_id: str | None, run_tag: str) -> ReadbackOutcome:
    """Parse one observations response body into a read-back outcome."""
    try:
        payload = json.loads(body.decode("utf-8")) if body else None
    except (UnicodeDecodeError, ValueError):
        payload = None
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        _log.warning("trace_readback.malformed_payload")
        return ReadbackOutcome.TRANSIENT_ERROR
    items = [item for item in payload["data"] if isinstance(item, dict)]
    if not items and _has_pagination_cursor(payload):
        # The v4 endpoint can return an empty slice that still carries a
        # cursor: an inconclusive page, never evidence of absence.
        _log.warning("trace_readback.empty_page_with_cursor")
        return ReadbackOutcome.TRANSIENT_ERROR
    matched = _observation_matches(items, session_id=session_id, run_tag=run_tag)
    return ReadbackOutcome.MATCH if matched else ReadbackOutcome.NO_MATCH


async def fetch_trace_observations(
    *,
    host: str,
    run_tag: str,
    session_id: str | None,
    public_key: str,
    secret_key: str,
    from_start_time: datetime,
    client_factory: Callable[..., Any] | None = None,
    http_timeout: httpx.Timeout = OBSERVATIONS_TIMEOUT,
) -> ReadbackOutcome:
    """One bounded read against the Langfuse v4 observations endpoint.

    Uses the repo's pinned outbound client (``farna.core.ssrf``) so the SSRF
    policy is identical to the settings host validation. Never raises: a
    timeout, non-2xx status, refused connection, malformed payload or
    oversized body is logged (without credentials) and reported as
    :attr:`ReadbackOutcome.TRANSIENT_ERROR`.
    """
    url = f"{host.rstrip('/')}{OBSERVATIONS_PATH}"
    params = _observations_params(from_start_time=from_start_time, run_tag=run_tag, session_id=session_id)
    factory = client_factory or pinned_async_client
    client = await _open_readback_client(factory, url)
    if client is None:
        return ReadbackOutcome.TRANSIENT_ERROR
    try:
        async with client.stream(
            "GET",
            url,
            params=params,
            auth=httpx.BasicAuth(public_key, secret_key),
            timeout=http_timeout,
        ) as response:
            if response.status_code < 200 or response.status_code >= 300:
                _log.warning(
                    "trace_readback.non_success_status",
                    extra={"status_code": response.status_code},
                )
                return ReadbackOutcome.TRANSIENT_ERROR
            body = await _read_bounded_body(response)
        if body is None:
            _log.warning("trace_readback.response_too_large")
            return ReadbackOutcome.TRANSIENT_ERROR
        return _interpret_observations_body(body, session_id=session_id, run_tag=run_tag)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        _log.warning(
            "trace_readback.transient_error",
            extra={"error_type": type(exc).__name__},
        )
        return ReadbackOutcome.TRANSIENT_ERROR
    finally:
        try:
            await client.aclose()
        except Exception:
            _log.warning("trace_readback.client_close_failed", exc_info=True)


def _readback_refs_from_config(config: Any) -> tuple[str | None, str, str] | None:
    """Extract ``(host, public_ref, secret_ref)`` when read-back is configured.

    Read-back runs only for an enabled Langfuse agent_trace block carrying both
    optional read references as well-formed ``secretref://`` vault references.
    """
    if not isinstance(config, dict):
        return None
    block = config.get("agent_trace")
    if not isinstance(block, dict) or block.get("enabled") is not True:
        return None
    provider = str(block.get("provider") or "").strip().lower()
    if provider != TRACE_PROVIDER_LANGFUSE:
        return None
    public_ref = str(block.get("read_public_key_ref") or "").strip()
    secret_ref = str(block.get("read_secret_key_ref") or "").strip()
    if not public_ref or not secret_ref:
        return None
    if not is_secret_ref(public_ref) or not is_secret_ref(secret_ref):
        return None
    raw_host = block.get("host")
    host = raw_host.strip() if isinstance(raw_host, str) and raw_host.strip() else None
    return host, public_ref, secret_ref


async def resolve_org_read_credentials(session: Any, organisation_id: uuid.UUID) -> LangfuseReadCredentials | None:
    """Resolve an organisation's optional Langfuse read credentials.

    Returns ``None`` when read-back is not configured (the flagged-off default)
    or the refs cannot be resolved; every failure is logged value-free and
    never surfaces a secret.
    """
    from farna.db.crud.observability import get_otel_config
    from farna.settings import get_settings

    config = await get_otel_config(session, organisation_id)
    parsed = _readback_refs_from_config(config)
    if parsed is None:
        return None
    host, public_ref, secret_ref = parsed
    try:
        backend = create_secrets_backend(fernet_key=get_settings().fernet_key, session=session)
        public_key = await resolve_credential(backend, public_ref)
        secret_key = await resolve_credential(backend, secret_ref)
    except asyncio.CancelledError:
        raise
    except CredentialReferenceError as exc:
        _log.warning(
            "trace_readback.credentials_unresolved",
            extra={"organisation_id": str(organisation_id), "reason": exc.reason},
        )
        return None
    except Exception as exc:
        _log.warning(
            "trace_readback.credentials_error",
            extra={"organisation_id": str(organisation_id), "error_type": type(exc).__name__},
        )
        return None
    return LangfuseReadCredentials(host=host, public_key=public_key, secret_key=secret_key)


def _snapshot_refs(rows: list[RunTraceRef]) -> list[_RefSnapshot]:
    return [
        _RefSnapshot(
            ref_id=row.id,
            host=row.host,
            run_tag=row.run_tag,
            session_id=row.session_id,
            status=row.status,
            confirmed_at=row.confirmed_at,
            created_at=row.created_at,
        )
        for row in rows
    ]


async def _load_verifiable_refs(
    session: Any,
    *,
    organisation_id: uuid.UUID,
    unverified_cutoff: datetime,
    settled_cutoff: datetime,
    limit: int,
) -> list[_RefSnapshot]:
    statement = (
        select(RunTraceRef)
        .where(
            RunTraceRef.organisation_id == organisation_id,
            RunTraceRef.provider == TRACE_PROVIDER_LANGFUSE,
            or_(
                and_(RunTraceRef.status.in_(UNVERIFIED_STATUSES), RunTraceRef.updated_at <= unverified_cutoff),
                and_(RunTraceRef.status.in_(SETTLED_RECHECK_STATUSES), RunTraceRef.updated_at <= settled_cutoff),
            ),
        )
        .order_by(RunTraceRef.updated_at.asc(), RunTraceRef.id.asc())
        .limit(limit)
    )
    result = await session.execute(statement)
    rows = list(result.scalars().all())
    return _snapshot_refs(rows)


async def _apply_planned_updates(
    session: Any,
    *,
    organisation_id: uuid.UUID,
    updates: list[_PlannedUpdate],
    now: datetime,
) -> None:
    for planned in updates:
        # Compare-and-set on the status the snapshot observed: a concurrent
        # writer (a run finishing while its ref was in flight) wins and the
        # next tick re-evaluates from the fresh row.
        await session.execute(
            update(RunTraceRef)
            .where(
                RunTraceRef.id == planned.ref_id,
                RunTraceRef.organisation_id == organisation_id,
                RunTraceRef.status == planned.previous_status,
            )
            .values(
                status=planned.status,
                confirmed_at=planned.confirmed_at,
                updated_at=now,
            ),
        )


#: Every status a read-back transition can land on, mapped to its sweep
#: counter key. A transition to any other status is a programming error, and
#: the direct index lookup fails loudly rather than booking an unnamed bucket.
_STATUS_COUNTER_KEYS: Final[dict[str, str]] = {
    TRACE_STATUS_CONFIRMED: "confirmed",
    TRACE_STATUS_PENDING: "pending",
    TRACE_STATUS_ABSENT: "absent",
    TRACE_STATUS_STALE: "stale",
}


async def _verify_org_refs(
    session_factory: Callable[..., Any],
    *,
    organisation_id: uuid.UUID,
    now: datetime,
    grace_window_seconds: int,
    recheck_interval_seconds: int,
    confirmed_recheck_interval_seconds: int,
    max_refs_per_org: int,
    readback: Callable[..., Any],
    counts: dict[str, int],
    deadline: float,
) -> None:
    unverified_cutoff = now - timedelta(seconds=recheck_interval_seconds)
    settled_cutoff = now - timedelta(seconds=confirmed_recheck_interval_seconds)
    async with background_session(organisation_id, session_factory=cast("Any", session_factory)) as session:
        credentials = await resolve_org_read_credentials(session, organisation_id)
        if credentials is None:
            counts["orgs_skipped_no_read_key"] += 1
            return
        snapshots = await _load_verifiable_refs(
            session,
            organisation_id=organisation_id,
            unverified_cutoff=unverified_cutoff,
            settled_cutoff=settled_cutoff,
            limit=max_refs_per_org,
        )
    if not snapshots:
        return
    counts["orgs_checked"] += 1
    planned_updates: list[_PlannedUpdate] = []
    for snapshot in snapshots:
        if time.monotonic() >= deadline:
            break
        host = snapshot.host or credentials.host
        if not host:
            continue
        outcome = await readback(
            host=host,
            run_tag=snapshot.run_tag,
            session_id=snapshot.session_id,
            public_key=credentials.public_key,
            secret_key=credentials.secret_key,
            from_start_time=_ensure_aware(snapshot.created_at) - timedelta(seconds=READBACK_LOOKBACK_SECONDS),
        )
        new_status, new_confirmed_at = apply_readback_outcome(
            current_status=snapshot.status,
            confirmed_at=snapshot.confirmed_at,
            outcome=outcome,
            ref_created_at=snapshot.created_at,
            now=now,
            grace_window_seconds=grace_window_seconds,
        )
        counts["refs_checked"] += 1
        if outcome is ReadbackOutcome.TRANSIENT_ERROR:
            counts["transient_errors"] += 1
        if new_status == snapshot.status:
            counts["unchanged"] += 1
        else:
            counts[_STATUS_COUNTER_KEYS[new_status]] += 1
        planned_updates.append(
            _PlannedUpdate(
                ref_id=snapshot.ref_id,
                previous_status=snapshot.status,
                status=new_status,
                confirmed_at=new_confirmed_at,
            ),
        )
    if not planned_updates:
        return
    async with background_session(organisation_id, session_factory=cast("Any", session_factory)) as session:
        await _apply_planned_updates(
            session,
            organisation_id=organisation_id,
            updates=planned_updates,
            now=now,
        )


def _empty_counts() -> dict[str, int]:
    return {
        "orgs_checked": 0,
        "orgs_skipped_no_read_key": 0,
        "refs_checked": 0,
        "confirmed": 0,
        "pending": 0,
        "absent": 0,
        "stale": 0,
        "unchanged": 0,
        "transient_errors": 0,
        "errors": 0,
    }


async def verify_trace_refs_sweep(
    session_factory: Callable[..., Any],
    *,
    org_ids: list[uuid.UUID] | None = None,
    budget_seconds: float = SWEEP_BUDGET_SECONDS,
    grace_window_seconds: int = GRACE_WINDOW_SECONDS,
    recheck_interval_seconds: int = RECHECK_INTERVAL_SECONDS,
    confirmed_recheck_interval_seconds: int = CONFIRMED_RECHECK_INTERVAL_SECONDS,
    max_refs_per_org: int = MAX_REFS_PER_ORG_PER_TICK,
    readback: Callable[..., Any] | None = None,
    now: datetime | None = None,
) -> dict[str, int]:
    """Bounded per-organisation sweep confirming trace refs via read-back.

    Runs from the 60s ``dispatcher_reconcile`` tick. Organisation-scoped: orgs
    come either from the caller or from ``organisations``, and every read/write
    happens inside a ``background_session`` bound to that organisation (RLS).
    Ref rows are read in one short transaction, the bounded HTTP reads happen
    outside it, and transitions are written in a second short transaction. A
    per-org failure is isolated and counted; cancellation propagates.
    """
    counts = _empty_counts()
    deadline = time.monotonic() + budget_seconds
    readback_fn = readback or fetch_trace_observations
    resolved_now = _ensure_aware(now)
    try:
        if org_ids is None:
            async with session_factory() as session, session.begin():
                org_ids = list((await session.execute(select(Organisation.id))).scalars())
        for org_id in org_ids:
            if time.monotonic() >= deadline:
                break
            try:
                from farna.core.cron_helpers import _bound_org

                async with _bound_org(org_id):
                    await _verify_org_refs(
                        session_factory,
                        organisation_id=org_id,
                        now=resolved_now,
                        grace_window_seconds=grace_window_seconds,
                        recheck_interval_seconds=recheck_interval_seconds,
                        confirmed_recheck_interval_seconds=confirmed_recheck_interval_seconds,
                        max_refs_per_org=max_refs_per_org,
                        readback=readback_fn,
                        counts=counts,
                        deadline=deadline,
                    )
            except asyncio.CancelledError:
                raise
            except Exception:
                counts["errors"] += 1
                _log.exception("trace_readback.sweep_org_failed", extra={"organisation_id": str(org_id)})
    except asyncio.CancelledError:
        raise
    except Exception:
        counts["errors"] += 1
        _log.exception("trace_readback.sweep_failed")
    return counts
