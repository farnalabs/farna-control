"""Shared run trace-reference contract: tags, safe links, persistence, reads.

A run keeps a small typed pointer to its external Langfuse trace. Farna never
stores, loads or renders trace content; it links out. The tags are a discovery
index, not a join key or proof. A harness-reported trace is never called
"verified": a read-back confirms it as ``confirmed`` with a timestamp.

This module is the single source of truth for:
* the status ladder and its derivation from observed facts,
* the exact tag strings (``farna:run_id=...`` / ``farna:node_id=...`` /
  ``farna:attempt=...`` plus the optional ``farna:instance=<org-slug>``),
* the per-node dispatch claim semantics of ``farna:attempt`` (shared with
  :func:`parse_attempt_number` and ``opencode_trace_config``),
* the Langfuse link builder (http/https hosts only; host and project id are
  snapshotted per ref so links never drift),
* the fail-open record/upsert helper and the run loader,
* the serialized contract shared by the REST detail response and the MCP
  ``get_run_status`` detail payload.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final
from urllib.parse import quote, urlsplit

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from farna.core.agent_event_evidence import parse_session_id
from farna.db.models.run_trace_ref import (
    TRACE_LINK_KIND_SESSION,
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
from farna.provenance_classes import ProvenanceClass

_log = logging.getLogger(__name__)

LANGFUSE_HOST_ENV: Final[str] = "LANGFUSE_HOST"
LANGFUSE_PROJECT_ID_ENV: Final[str] = "LANGFUSE_PROJECT_ID"

_MAX_HOST_LEN: Final[int] = 512
_MAX_PROJECT_ID_LEN: Final[int] = 255
_MAX_SESSION_ID_LEN: Final[int] = 255
_MAX_NODE_ID_LEN: Final[int] = 512
_MAX_TAG_LEN: Final[int] = 512

# Langfuse enforces a maximum of 200 characters per tag
# (https://langfuse.com/docs/tracing-features/tags); an over-length tag is
# dropped by Langfuse, so the optional instance tag is truncated deterministically
# to fit. The prefix is 15 chars, leaving 185 for the slug.
_LANGFUSE_MAX_TAG_LEN: Final[int] = 200
_INSTANCE_TAG_PREFIX: Final[str] = "farna:instance="
_MAX_INSTANCE_SLUG_LEN: Final[int] = _LANGFUSE_MAX_TAG_LEN - len(_INSTANCE_TAG_PREFIX)
_INSTANCE_SLUG_RE: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9_.:-]+")

_STATUS_RANK: Final[dict[str, int]] = {
    TRACE_STATUS_ABSENT: 0,
    TRACE_STATUS_UNVERIFIABLE: 0,
    TRACE_STATUS_CONFIGURED: 1,
    TRACE_STATUS_SESSION_SEEN: 2,
    TRACE_STATUS_PENDING: 3,
    TRACE_STATUS_STALE: 4,
    TRACE_STATUS_CONFIRMED: 5,
}

__all__ = [
    "LANGFUSE_HOST_ENV",
    "LANGFUSE_PROJECT_ID_ENV",
    "TRACE_LINK_KIND_SESSION",
    "TRACE_PROVIDER_LANGFUSE",
    "TRACE_STATUS_LADDER",
    "LangfuseTarget",
    "build_instance_tag",
    "build_tags",
    "build_trace_link",
    "derive_trace_status",
    "load_trace_refs",
    "parse_attempt_number",
    "record_run_trace_refs",
    "record_trace_ref",
    "resolve_langfuse_target",
    "resolve_langfuse_target_for_org",
    "trace_ref_contract",
    "trace_ref_provenance",
]


@dataclass(frozen=True)
class LangfuseTarget:
    """Snapshotted Langfuse host/project identity (each may be absent)."""

    host: str | None
    project_id: str | None

    @property
    def configured(self) -> bool:
        return bool(self.host and self.project_id)


def _clean_component(value: Any, *, max_len: int) -> str | None:
    if not isinstance(value, str):
        return None
    candidate = value.strip()
    if not candidate or len(candidate) > max_len:
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in candidate):
        return None
    return candidate


def _normalise_host(value: Any) -> str | None:
    candidate = _clean_component(value, max_len=_MAX_HOST_LEN)
    if candidate is None or any(ch.isspace() for ch in candidate):
        return None
    parsed = urlsplit(candidate)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        return None
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        return None
    base = f"{parsed.scheme.lower()}://{parsed.netloc}{parsed.path}".rstrip("/")
    return base[:_MAX_HOST_LEN] or None


def resolve_langfuse_target() -> LangfuseTarget:
    """Read the configured Langfuse target from the process environment.

    Bounded legacy fallback: :func:`resolve_langfuse_target_for_org` consults
    the process environment ONLY when the organisation has no stored
    ``agent_trace`` block at all. Once the organisation configures the
    setting, that stored destination is authoritative (including disabled).
    """
    host = _normalise_host(os.environ.get(LANGFUSE_HOST_ENV))
    project_id = _clean_component(os.environ.get(LANGFUSE_PROJECT_ID_ENV), max_len=_MAX_PROJECT_ID_LEN)
    return LangfuseTarget(host=host, project_id=project_id)


def _langfuse_target_from_agent_trace(agent_trace: Any) -> LangfuseTarget:
    """Derive the snapshotted target from the org ``agent_trace`` block."""
    if not isinstance(agent_trace, dict) or agent_trace.get("enabled") is not True:
        return LangfuseTarget(host=None, project_id=None)
    provider = str(agent_trace.get("provider") or "").strip().lower()
    if provider != TRACE_PROVIDER_LANGFUSE:
        return LangfuseTarget(host=None, project_id=None)
    host = _normalise_host(agent_trace.get("host"))
    project_id = _clean_component(agent_trace.get("project_id"), max_len=_MAX_PROJECT_ID_LEN)
    return LangfuseTarget(host=host, project_id=project_id)


async def resolve_langfuse_target_for_org(session: AsyncSession, organisation_id: uuid.UUID) -> LangfuseTarget:
    """Resolve the Langfuse target for one organisation's run trace refs.

    The organisation's ``otel_config_json.agent_trace`` destination is the
    source for host/project (the same setting the sandbox boot-time trace
    injection uses). An explicitly stored block — enabled or disabled — is
    authoritative and never falls back to process env. The env fallback
    applies only when no ``agent_trace`` block was ever stored for the org.
    """
    from farna.db.crud.observability import get_otel_config

    config = await get_otel_config(session, organisation_id)
    if not isinstance(config, dict):
        config = {}
    if "agent_trace" in config:
        return _langfuse_target_from_agent_trace(config.get("agent_trace"))
    return resolve_langfuse_target()


def build_trace_link(
    *,
    host: str | None,
    project_id: str | None,
    session_id: str | None,
) -> tuple[str | None, str | None]:
    """Build the outbound Langfuse session link, or ``(None, None)``.

    Only an ``http``/``https`` host is accepted (``javascript:``, ``data:`` and
    every other scheme are rejected). All three inputs are required; a missing
    or unusable one yields no link rather than a partial URL.
    """
    safe_host = _normalise_host(host)
    safe_project = _clean_component(project_id, max_len=_MAX_PROJECT_ID_LEN)
    safe_session = _clean_component(session_id, max_len=_MAX_SESSION_ID_LEN)
    if safe_host is None or safe_project is None or safe_session is None:
        return None, None
    link = f"{safe_host}/project/{quote(safe_project, safe='')}/sessions/{quote(safe_session, safe='')}"
    return link, TRACE_LINK_KIND_SESSION


def _normalise_instance_slug(value: Any) -> str | None:
    """Normalise an organisation slug for the optional ``farna:instance`` tag.

    Trims surrounding whitespace; rejects ``None``/empty, control characters
    and any character outside ASCII letters/digits/underscore/dot/colon/hyphen.
    Disallowed characters are rejected (the tag is omitted) rather than
    rewritten, so a slug is never silently altered into a different identifier.
    Over-length slugs are truncated deterministically to fit Langfuse's 200
    character per-tag limit.
    """
    if not isinstance(value, str):
        return None
    candidate = value.strip()
    if not candidate:
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in candidate):
        return None
    if _INSTANCE_SLUG_RE.fullmatch(candidate) is None:
        return None
    return candidate[:_MAX_INSTANCE_SLUG_LEN]


def build_instance_tag(instance: Any) -> str | None:
    """Return the optional ``farna:instance=<slug>`` tag, or ``None``.

    The slug is the non-secret organisation slug. A missing, empty, control or
    disallowed-character slug yields ``None`` so the caller omits the tag. A
    slug longer than 185 chars is truncated deterministically so the completed
    tag stays within Langfuse's 200-character per-tag limit (tags over the limit
    are dropped by Langfuse).
    """
    slug = _normalise_instance_slug(instance)
    if slug is None:
        return None
    return f"{_INSTANCE_TAG_PREFIX}{slug}"


def build_tags(
    *,
    run_id: uuid.UUID | str,
    node_id: str,
    attempt: int,
    instance: str | None = None,
) -> tuple[str, ...]:
    """Return the exact farna correlation tags for one node dispatch.

    Always returns ``(run_tag, node_tag, attempt_tag)``; appends
    ``farna:instance=<slug>`` when a usable instance slug is supplied.

    ``attempt`` is the per-node dispatch claim number carried by the dispatch
    attempt key (``run:<run_id>:node:<node_id>:<claim_count>``). It increments
    on re-claim/re-dispatch of the run and is NOT a model-retry count inside
    one sandbox.
    """
    tags = [
        f"farna:run_id={run_id}",
        f"farna:node_id={node_id}",
        f"farna:attempt={attempt}",
    ]
    instance_tag = build_instance_tag(instance)
    if instance_tag is not None:
        tags.append(instance_tag)
    return tuple(tags)


def trace_ref_provenance() -> dict[str, str]:
    """Per-fact provenance classes for a trace reference (kept separate)."""
    return {
        "trace": ProvenanceClass.REPORTED.value,
        "session_id": ProvenanceClass.OBSERVED.value,
        "tags": ProvenanceClass.DERIVED.value,
    }


def derive_trace_status(
    *,
    session_id: str | None,
    host: str | None,
    project_id: str | None,
) -> str:
    """Derive the trace-ref status from what Farna actually observed.

    ``session_seen`` when the harness stream carried a session id and the
    Langfuse target is configured; ``unverifiable`` when a session was seen
    but no target exists to build or later verify a link; ``configured`` when
    the target exists but no session id was observed; ``absent`` otherwise.
    """
    has_session = _clean_component(session_id, max_len=_MAX_SESSION_ID_LEN) is not None
    has_target = _normalise_host(host) is not None and _clean_component(project_id, max_len=_MAX_PROJECT_ID_LEN) is not None
    if has_session:
        return TRACE_STATUS_SESSION_SEEN if has_target else TRACE_STATUS_UNVERIFIABLE
    return TRACE_STATUS_CONFIGURED if has_target else TRACE_STATUS_ABSENT


def parse_attempt_number(attempt_key: str | None) -> int:
    """Return the dispatch claim number suffix of an attempt key (default ``1``).

    The suffix of ``run:<run_id>:node:<node_id>:<claim_count>`` is the
    per-node dispatch claim number: it increments when the run is
    re-claimed/re-dispatched, and is not a model-retry count inside one
    sandbox. Non-numeric or missing suffixes fall back to ``1``.
    """
    if isinstance(attempt_key, str):
        _, sep, suffix = attempt_key.rpartition(":")
        if sep and suffix.isdigit():
            return int(suffix)
    return 1


def _parse_node_id(value: Any) -> str | None:
    return _clean_component(value, max_len=_MAX_NODE_ID_LEN)


def _first_session_id(raw_values: list[Any]) -> str | None:
    for raw in raw_values:
        found = parse_session_id(raw if isinstance(raw, str) else None)
        if found is not None:
            return found
    return None


def _telemetry_observations(telemetry: Any) -> Iterator[tuple[str, int, Any]]:
    if not isinstance(telemetry, dict):
        return
    for raw_node_id, entry in telemetry.items():
        if not isinstance(entry, dict):
            continue
        node_id = _parse_node_id(raw_node_id)
        if node_id is None:
            continue
        attempt_key = entry.get("attempt_key")
        attempt = parse_attempt_number(attempt_key if isinstance(attempt_key, str) else None)
        yield node_id, attempt, entry.get("agent_stdout")


def _marker_observations(markers: Any) -> Iterator[tuple[str, int, Any]]:
    if not isinstance(markers, dict):
        return
    for storage_key, marker in markers.items():
        if not isinstance(marker, dict):
            continue
        node_id = _parse_node_id(marker.get("node_id"))
        if node_id is None:
            continue
        attempt_key = marker.get("attempt_key")
        if not isinstance(attempt_key, str):
            attempt_key = storage_key if isinstance(storage_key, str) else None
        yield node_id, parse_attempt_number(attempt_key), marker.get("raw_output")


def _collect_observations(telemetry: Any, markers: Any) -> dict[tuple[str, int], list[Any]]:
    grouped: dict[tuple[str, int], list[Any]] = {}
    for node_id, attempt, raw_output in _telemetry_observations(telemetry):
        grouped.setdefault((node_id, attempt), []).append(raw_output)
    for node_id, attempt, raw_output in _marker_observations(markers):
        grouped.setdefault((node_id, attempt), []).append(raw_output)
    return grouped


@dataclass(frozen=True)
class _TraceRefWrite:
    organisation_id: uuid.UUID
    run_id: uuid.UUID
    node_id: str
    attempt: int
    provider: str
    host: str | None
    project_id: str | None
    session_id: str | None
    link: str | None
    link_kind: str | None
    run_tag: str
    node_tag: str
    attempt_tag: str
    status: str
    requested_status: str | None
    provenance: dict[str, str]
    confirmed_at: datetime | None


def _new_trace_ref(record: _TraceRefWrite) -> RunTraceRef:
    return RunTraceRef(
        organisation_id=record.organisation_id,
        run_id=record.run_id,
        node_id=record.node_id,
        attempt=record.attempt,
        provider=record.provider,
        host=record.host,
        project_id=record.project_id,
        run_tag=record.run_tag,
        node_tag=record.node_tag,
        attempt_tag=record.attempt_tag,
        session_id=record.session_id,
        link=record.link,
        link_kind=record.link_kind,
        status=record.status,
        provenance=record.provenance,
        confirmed_at=record.confirmed_at,
    )


def _merge_trace_status(existing_status: str, requested_status: str | None, candidate_status: str) -> str:
    if existing_status in {TRACE_STATUS_CONFIRMED, TRACE_STATUS_STALE}:
        if requested_status in {TRACE_STATUS_CONFIRMED, TRACE_STATUS_STALE}:
            return requested_status
        return existing_status
    if requested_status in {TRACE_STATUS_CONFIRMED, TRACE_STATUS_STALE}:
        return requested_status
    if _STATUS_RANK.get(candidate_status, 0) >= _STATUS_RANK.get(existing_status, 0):
        return candidate_status
    return existing_status


def _existing_link(existing: RunTraceRef, host: str | None, project_id: str | None, session_id: str | None) -> tuple[str | None, str | None]:
    if existing.link is not None:
        return existing.link, existing.link_kind
    return build_trace_link(host=host, project_id=project_id, session_id=session_id)


def _apply_existing(existing: RunTraceRef, record: _TraceRefWrite) -> None:
    effective_host = existing.host or record.host
    effective_project = existing.project_id or record.project_id
    effective_session = existing.session_id or record.session_id
    effective_link, effective_link_kind = _existing_link(existing, effective_host, effective_project, effective_session)
    candidate_status = record.requested_status or derive_trace_status(
        session_id=effective_session,
        host=effective_host,
        project_id=effective_project,
    )
    existing.host = effective_host
    existing.project_id = effective_project
    existing.run_tag = record.run_tag
    existing.node_tag = record.node_tag
    existing.attempt_tag = record.attempt_tag
    existing.session_id = effective_session
    existing.link = effective_link
    existing.link_kind = effective_link_kind
    existing.status = _merge_trace_status(existing.status, record.requested_status, candidate_status)
    existing.confirmed_at = record.confirmed_at if record.confirmed_at is not None else existing.confirmed_at
    existing.provenance = record.provenance


def _log_write_failed(record: _TraceRefWrite) -> None:
    _log.warning(
        "trace_refs.write_failed",
        extra={"run_id": str(record.run_id), "node_id": record.node_id, "attempt": record.attempt},
        exc_info=True,
    )


async def _resolve_trace_write_conflict(
    session: AsyncSession,
    select_existing: Any,
    record: _TraceRefWrite,
) -> bool:
    try:
        async with session.begin_nested():
            existing = (await session.execute(select_existing)).scalar_one_or_none()
            if existing is not None:
                _apply_existing(existing, record)
                return True
            _log.warning(
                "trace_refs.conflict_unresolved",
                extra={"run_id": str(record.run_id), "node_id": record.node_id, "attempt": record.attempt},
            )
            return False
    except asyncio.CancelledError:
        raise
    except Exception:
        _log_write_failed(record)
        return False


async def _persist_trace_ref(
    session: AsyncSession,
    select_existing: Any,
    record: _TraceRefWrite,
) -> bool:
    try:
        async with session.begin_nested():
            existing = (await session.execute(select_existing)).scalar_one_or_none()
            if existing is None:
                session.add(_new_trace_ref(record))
            else:
                _apply_existing(existing, record)
        return True
    except asyncio.CancelledError:
        raise
    except IntegrityError:
        return await _resolve_trace_write_conflict(session, select_existing, record)


async def record_trace_ref(
    session: AsyncSession,
    *,
    organisation_id: uuid.UUID,
    run_id: uuid.UUID,
    node_id: str,
    attempt: int,
    provider: str = TRACE_PROVIDER_LANGFUSE,
    host: str | None = None,
    project_id: str | None = None,
    session_id: str | None = None,
    status: str | None = None,
    confirmed_at: datetime | None = None,
) -> bool:
    """Upsert one trace reference fail-open (a write failure never raises).

    Returns ``True`` when the row was written, ``False`` when the input is
    unusable or the write failed. Any failure is logged and contained in a
    savepoint so the caller's run transaction or terminal status is untouched.
    """
    safe_node_id = _parse_node_id(node_id)
    if safe_node_id is None or not isinstance(attempt, int) or attempt < 0:
        _log.warning("trace_refs.invalid_input", extra={"run_id": str(run_id), "node_id": str(node_id), "attempt": str(attempt)})
        return False
    safe_host = _normalise_host(host)
    safe_project = _clean_component(project_id, max_len=_MAX_PROJECT_ID_LEN)
    safe_session = _clean_component(session_id, max_len=_MAX_SESSION_ID_LEN)
    if status is not None and status not in TRACE_STATUS_LADDER:
        _log.warning("trace_refs.invalid_status", extra={"run_id": str(run_id), "status": status})
        return False
    link, link_kind = build_trace_link(host=safe_host, project_id=safe_project, session_id=safe_session)
    tags = build_tags(run_id=run_id, node_id=safe_node_id, attempt=attempt)
    run_tag, node_tag, attempt_tag = tags[0], tags[1], tags[2]
    if len(node_tag) > _MAX_TAG_LEN:
        _log.warning("trace_refs.node_tag_too_long", extra={"run_id": str(run_id), "node_id_len": len(safe_node_id)})
        return False
    record = _TraceRefWrite(
        organisation_id=organisation_id,
        run_id=run_id,
        node_id=safe_node_id,
        attempt=attempt,
        provider=provider,
        host=safe_host,
        project_id=safe_project,
        session_id=safe_session,
        link=link,
        link_kind=link_kind,
        run_tag=run_tag,
        node_tag=node_tag,
        attempt_tag=attempt_tag,
        status=status or derive_trace_status(session_id=safe_session, host=safe_host, project_id=safe_project),
        requested_status=status,
        provenance=trace_ref_provenance(),
        confirmed_at=confirmed_at,
    )
    select_existing = select(RunTraceRef).where(
        RunTraceRef.organisation_id == organisation_id,
        RunTraceRef.run_id == run_id,
        RunTraceRef.node_id == safe_node_id,
        RunTraceRef.attempt == attempt,
        RunTraceRef.provider == provider,
    )
    try:
        return await _persist_trace_ref(session, select_existing, record)
    except asyncio.CancelledError:
        raise
    except Exception:
        _log_write_failed(record)
        return False


async def record_run_trace_refs(
    session: AsyncSession,
    *,
    organisation_id: uuid.UUID,
    run_id: uuid.UUID,
    telemetry: dict[str, Any] | None,
    markers: dict[str, Any] | None,
    target: LangfuseTarget | None = None,
) -> int:
    """Persist trace refs for every observed node attempt, fail-open.

    Collects candidate streams from the merged node telemetry
    (``agent_stdout`` + ``attempt_key``) and the retained raw-output markers,
    parses the observed OpenCode ``sessionID`` and writes one row per
    ``(node_id, attempt, provider)``. Unconfigured runs with no observed
    session id produce no rows (nothing to point at). ANY failure is logged
    and swallowed — a trace ref can never change a run's outcome.
    """
    try:
        resolved = target if target is not None else await resolve_langfuse_target_for_org(session, organisation_id)
        grouped = _collect_observations(telemetry, markers)
        written = 0
        for (node_id, attempt), raw_values in grouped.items():
            session_id = _first_session_id(raw_values)
            if session_id is None and not (resolved.host or resolved.project_id):
                continue
            persisted = await record_trace_ref(
                session,
                organisation_id=organisation_id,
                run_id=run_id,
                node_id=node_id,
                attempt=attempt,
                host=resolved.host,
                project_id=resolved.project_id,
                session_id=session_id,
            )
            if persisted:
                written += 1
        return written
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.warning("trace_refs.record_run_failed", extra={"run_id": str(run_id)}, exc_info=True)
        return 0


async def load_trace_refs(
    session: AsyncSession,
    *,
    run_id: uuid.UUID,
    organisation_id: uuid.UUID,
) -> list[RunTraceRef]:
    """Load every trace reference for one run, in deterministic order."""
    result = await session.execute(
        select(RunTraceRef)
        .where(
            RunTraceRef.organisation_id == organisation_id,
            RunTraceRef.run_id == run_id,
        )
        .order_by(RunTraceRef.node_id.asc(), RunTraceRef.attempt.asc(), RunTraceRef.provider.asc()),
    )
    return list(result.scalars().all())


def trace_ref_contract(row: RunTraceRef) -> dict[str, Any]:
    """The serialized trace-ref contract shared by REST and MCP detail reads."""
    provenance = row.provenance if isinstance(row.provenance, dict) else {}
    confirmed_at: str | None = None
    if isinstance(row.confirmed_at, datetime):
        confirmed_at = row.confirmed_at.isoformat()
    return {
        "provider": row.provider,
        "node_id": row.node_id,
        "attempt": row.attempt,
        "host": row.host,
        "project_id": row.project_id,
        "run_tag": row.run_tag,
        "node_tag": row.node_tag,
        "attempt_tag": row.attempt_tag,
        "session_id": row.session_id,
        "link": row.link,
        "link_kind": row.link_kind,
        "status": row.status,
        "provenance": provenance,
        "confirmed_at": confirmed_at,
    }
