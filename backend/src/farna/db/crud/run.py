"""CRUD for Run records.

All functions require RLS org context to be set by the caller.
"""

import asyncio
import hashlib
import json
import logging
import re
import time
import uuid
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, fields
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from operator import attrgetter
from types import SimpleNamespace
from typing import Any, TypedDict, TypeGuard, Unpack

from sqlalchemy import Date, and_, bindparam, case, cast, delete, func, or_, select, text, update
from sqlalchemy.exc import IntegrityError, ProgrammingError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer, selectinload

from farna.binding_snapshot import RunSnapshotReference, mint_run_binding_snapshot_in_session
from farna.capture.redaction import capture_tombstone_payload, scrub_capture_payload
from farna.connectors.base import connector_binding_operation
from farna.core.exceptions import (
    DeploymentDrainError,
    OrgDeletedError,
    PipelineNotRunnableError,
    RateLimitConflictError,
    SnapshotPipelineMismatchError,
)
from farna.credential_redaction import scrub_text_credentials
from farna.db.crud._gate_advisory_lock import acquire_deployment_drain_lock
from farna.db.crud.base import PageResult
from farna.db.crud.daily_run_count import (
    coerce_decimal_or_none,
    delete_run_budget_reservations_for_runs,
    reserve_run_budget,
    settle_run_budget,
)
from farna.db.crud.notifications import create_notification
from farna.db.crud.observation_capture import capture_record, configuration_snapshot_payload
from farna.db.crud.organisation import get_organisation
from farna.db.crud.pagination import CursorPaginator
from farna.db.crud.run_node_outputs import (
    DualWriteError,
    read_run_node_outputs_raw,
    replace_run_node_outputs,
)
from farna.db.crud.team_scope import account_team_scope_clause, team_scope_clause
from farna.db.lifecycle_refs import (
    _RESERVED_INPUT_PAYLOAD_KEYS,
    _SOURCE_RANK,
    REFS_EVENT_ASSIGNED_SOURCE,
    REFS_EVENT_DISMISSAL_SUPPRESSED,
    REFS_EVENT_MALFORMED,
    REFS_EVENT_UNKNOWN_SOURCE,
    WIRE_REFS_ALIAS_KEY,
    WORK_ITEM_REFS_KEY,
    assigned_source_for_trigger,
    canonical_work_item_id,
    normalise_ref_entry,
    notify_refs_event,
    notify_refs_shadow_strip_hit,
    sort_canonical_refs,
    validate_ref_entry,
)
from farna.db.models.journey import Journey
from farna.db.models.notification import Notification
from farna.db.models.pipeline import Pipeline
from farna.db.models.pipeline_snapshot import PipelineSnapshot
from farna.db.models.run import (
    ACTIVE_RUN_STATUSES,
    AWAITING_HUMAN_STATUS,
    CANCEL_REASON_USER_REQUESTED,
    CANCEL_REASON_VALUES,
    CANCELLED_BY_SYSTEM,
    EXECUTION_ORIGIN_DISPATCHED,
    HITL_PARKED_STATUS,
    PIPELINE_CAPACITY_STATUSES,
    RUN_GROUP_KIND_RESUME,
    RUN_GROUP_KIND_VALUES,
    RUN_STATUS_WHITELIST,
    TERMINAL_STATUSES,
    Run,
)
from farna.db.models.trigger import (
    OBSERVABILITY_ALERT_PROVIDERS,
    OBSERVABILITY_ALERT_STORED_TYPE,
    OBSERVABILITY_ALERT_TRIGGER_TYPE,
)
from farna.db.rls import OutputsRlsMismatch, read_rls_org
from farna.db.sqlstates import DUAL_WRITE_RETRYABLE_SQLSTATES, sqlstate_of
from farna.db.unique_violation import is_unique_violation
from farna.endpoint_profiles import endpoint_profile_from_pipeline_config
from farna.floor_components import require_floor_components
from farna.lifecycle import allowed_from_for_target
from farna.ports import BindingRefusedError
from farna.queue_priority import QUEUE_PRIORITY_DEFAULT, QueuePriorityError, validate_queue_priority
from farna.settings import work_item_refs_cap
from farna.vocab_compat import STORAGE_TERMINAL_STATUS_SQL, to_storage_status, to_storage_statuses

_log = logging.getLogger(__name__)

# Capacity-block reason markers (B5). Set on error_code when a run is demoted
# back to pending because a capacity limit was hit; distinct from terminal
# failure codes (never_dispatched, worker_lost, capacity_timeout, ...).
ERROR_CODE_ORG_CAPACITY_LIMITED = "org_capacity_limited"
ERROR_CODE_PIPELINE_CAPACITY = "pipeline_capacity"
ERROR_CODE_CAPACITY_TIMEOUT = "capacity_timeout"
# Non-terminal markers that operators must be able to distinguish from real
# failures. The stale-run sweep exempts runs carrying these markers.
CAPACITY_MARKERS = frozenset({ERROR_CODE_ORG_CAPACITY_LIMITED, ERROR_CODE_PIPELINE_CAPACITY})


def _canonicalize_error_for_write(code: str, detail: str | None) -> tuple[str | None, str | None]:
    """Lazy bridge to the shared write-time taxonomy canonicaliser.

    Imported inside the call (not at module load) because ``farna.core.pipeline_engine``
    imports the audit logger, which imports this CRUD module.
    """
    from farna.core.pipeline_engine.error_codes import canonicalize_error_for_write

    return canonicalize_error_for_write(code, detail)


# FAR-967 F1: marker embedded in the error_detail of a run blocked by a
# snapshot policy-gate pin fingerprint mismatch. The override seam
# (``recovery.guardrail_override``) matches this literal to refuse remediating
# a pin-integrity failure — an operator-supplied input cannot fix a corrupted
# snapshot, so the only remediation is a NEW run. Single-sourced here so the
# stamping site (``_verify_policy_gate_pin_fingerprint``) and the refusal site
# can never drift apart.
POLICY_GATE_PIN_MISMATCH_MARKER = "snapshot policy-gate pin fingerprint mismatch"

# Day-key format used for run-usage bucketing and the --older-than parser.
_DAY_FORMAT = "%Y-%m-%d"


class WorkItemRefsRequiredError(Exception):
    """A pipeline requires work-item refs but the delivery supplied none (FAR-794).

    Raised by ``create_run`` / ``coalesce_pending_run`` when the pipeline's
    ``run_context_defaults.work_item_refs_required`` flag is set and the
    canonicalised ref set is empty. The API layer maps this to HTTP 422 so the
    caller knows the delivery was rejected for a missing, not malformed,
    field.
    """

    def __init__(self, pipeline_id: uuid.UUID) -> None:
        self.pipeline_id = pipeline_id
        super().__init__(f"pipeline {pipeline_id} requires work_item_refs but none were supplied")


class WorkItemRefsCapExceededError(Exception):
    """A caller supplied more work-item refs than the unified cap allows."""

    def __init__(self, *, limit: int, submitted: int) -> None:
        self.limit = limit
        self.submitted = submitted
        super().__init__(self.detail)

    @property
    def detail(self) -> str:
        return f"Too many work_item_refs: supplied {self.submitted}, the cap is {self.limit}"


# FAR-438 run-record idempotency-key persistence. The run record stores its STABLE
# logical idempotency identity ``<pipeline_id>:<run_number>`` (NOT a per-replay
# ``run_id`` — a fresh UUID fork would mint a new key on every re-run and
# silently defeat dedupe). These helpers live HERE (the DB layer owns the run
# record) because import-linter forbids ``farna.db`` importing ``farna.core``;
# the derivation + dedupe that CONSUME the persisted value live in
# ``farna.core.pipeline_engine.idempotency``. The ``<id>:<number>`` shape regex
# mirrors ``_RUN_REF_RE`` there; the two copies are a deliberate layering
# trade-off (DB cannot import core, so they cannot share one definition).
_RUN_IDEMPOTENCY_REF_RE = re.compile(r"^[A-Za-z0-9_-]+:\d+$")


def run_idempotency_ref(pipeline_id: uuid.UUID, run_number: int) -> str:
    """Build the stable logical run identity ``<pipeline_id>:<run_number>`` (FAR-438).

    This is the run-scoped value persisted on the run record. A re-run that
    restores the SAME run reuses the same ``run_number`` (allocated once per
    org), so the reference — and every per-node key derived from it — is stable
    across the re-run. It is deliberately NOT the per-replay ``run_id``.
    """
    return f"{pipeline_id}:{run_number}"


def run_idempotency_key(run_ref: str) -> str:
    """Validate *run_ref* and return the value to persist on the run record (FAR-438).

    Enforces the ``<id>:<number>`` contract at the persist boundary so a naive
    per-replay ``run_id`` fails loudly instead of silently persisting a value
    that mints a fresh key every re-run.
    """
    if not isinstance(run_ref, str) or not _RUN_IDEMPOTENCY_REF_RE.match(run_ref):
        raise ValueError(f"run_ref must be the stable logical run identity '<pipeline_id>:<run_number>' (recomputed on a re-run), NOT the per-replay run_id; got {run_ref!r}")
    return run_ref


# Legacy underscore alias for the neutral helper (see farna.db.unique_violation).
_is_unique_violation = is_unique_violation


# The canonical whitelist of run statuses (the closed ``ck_runs_status``
# vocabulary). FAR-2705: imported from the run-lifecycle single source of truth
# via the model re-export — ``transition_run`` and ``update_run_status`` refuse
# any status outside it (a typo would otherwise silently violate the CHECK
# constraint at commit time, or worse write an unknown status on backends
# without the constraint).

# Trigger types exempt from the org-wide pause. A new trigger type defaults to
# PAUSED (fail-closed) unless explicitly added here AND it passes trigger_id to
# create_run (types that create runs without a Trigger row, like scheduled
# reports / variants, are NOT pause-gated — see the create_run gate comment).
PAUSE_EXEMPT_TRIGGER_TYPES = frozenset({"manual", "correction"})

# Stats-only failure groupings — NOT interchangeable with TERMINAL_STATUSES. The
# nosemgrep: python-duplicate-string-literal -- pre-existing duplicate literal; baseline span shifted by this change
# per-day "failed" bucket also counts the legacy ``expired`` spelling (a run
# demoted before the status-set cleanup), while the failure-reason breakdown
# only attributes genuinely failed executions (a cancelled run has no reason).
_FAILURE_BUCKET_STATUSES: frozenset[str] = frozenset({"failed", "cancelled", "check_failed", "expired", "stalled", "compensation_failed", "router_no_match"})
_FAILURE_REASON_STATUSES: frozenset[str] = frozenset({"failed", "check_failed", "stalled", "compensation_failed", "router_no_match"})

_SANDBOX_CONCURRENCY_KEY = "sandbox_concurrency_limit"
_SANDBOX_CONCURRENCY_MAX = 100
# FAR-589 D3b: the Docker-tier default for an ABSENT ``sandbox_concurrency_limit``
# key (ADR 029 as amended). The provider-filtered Docker-tier count that enforces
# this default is D8's; the reader only reports it (``is_default=True``). No
# numeric seeding anywhere — the default is resolved at read time, never written.
_SANDBOX_CONCURRENCY_DEFAULT = 4

_RUN_CONCURRENCY_KEY = "run_concurrency_limit"
_RUN_CONCURRENCY_MIN = 1
_RUN_CONCURRENCY_MAX = 100

# FAR-604 queue coalescing: the reserved payload field carrying the stable
# per-work-item coalesce key. System-injected (never forgeable via
# input_payload — the strip in create_run/coalesce_pending_run runs first),
# so the coalesce lookup can find a trigger's pending run for the same work
# item without a dedicated column. ``COALESCE_KEY_FIELD`` is the public alias
# consumed outside the db layer (hitl_manager gate coalescing reads the same
# stamp off runs reaching a HITL gate — FAR-604 D4).
_COALESCE_KEY_FIELD = "_coalesce_key"
COALESCE_KEY_FIELD = _COALESCE_KEY_FIELD
# FAR-1034 in-flight suppression: the reserved payload field carrying the
# CI-failure coalesce key (``ci-failure:pr:<n>:sha:<sha>``). Stamped AFTER the
# reserved-key strip, exactly like ``_coalesce_key``, so it survives a trigger's
# ``payload_mapping`` (which REPLACES the payload wholesale when non-empty).
# Without this stamp the in-flight leg would re-derive the key from the mapped
# payload and silently find nothing whenever the mapping renames or drops
# ``prNumber`` / ``headSha`` — the fix would be inert in exactly the
# deployments that observed the duplicate-run incident.
_CI_FAILURE_COALESCE_KEY_FIELD = "_ci_failure_coalesce_key"
CI_FAILURE_COALESCE_KEY_FIELD = _CI_FAILURE_COALESCE_KEY_FIELD
# Bounded candidate scan for non-Postgres backends (no server-side JSON path
# filter available): pending runs of ONE pipeline only. Public alias (qa F15):
# the HITL gate-coalescing scan imports the SAME cap so the two bounded-scan
# conventions cannot drift.
_COALESCE_CANDIDATE_LIMIT = 200
COALESCE_CANDIDATE_LIMIT = _COALESCE_CANDIDATE_LIMIT


def read_coalesce_key(payload: Any) -> str | None:
    """Read the coalesce key off a stored run input payload (qa F15).

    Shared extraction for every consumer that matches a run by its work-item
    key (``coalesce_pending_run``'s non-Postgres candidate scan and the HITL
    gate coalescing's entity match). Accepts the raw stored payload — a dict,
    a JSON string (some backends hand back TEXT), or None — and returns the
    key string or None when absent/falsy/foreign-shaped.
    """
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except (ValueError, TypeError):
            payload = None
    if not isinstance(payload, dict):
        return None
    value = payload.get(_COALESCE_KEY_FIELD)
    return str(value) if value else None


def read_ci_failure_coalesce_key(payload: Any) -> str | None:
    """Read the CI-failure coalesce key off a stored run input payload.

    Mirrors :func:`read_coalesce_key`: accepts the raw stored payload — a dict,
    a JSON string (some backends hand back TEXT), or None — and returns the key
    string or None when absent/falsy/foreign-shaped.

    The key is engine-stamped at run creation (``create_run`` →
    ``_inject_engine_payload_keys``) from the POST-guardrail payload, BEFORE a
    trigger's ``payload_mapping`` can drop ``prNumber`` / ``headSha``. Reading
    the stamp is therefore robust to any mapping; the in-flight leg's
    ``derive_ci_failure_coalesce_key`` fallback only serves legacy rows created
    before the stamp existed (and rows whose payload happened to pass through
    verbatim).
    """
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except (ValueError, TypeError):
            payload = None
    if not isinstance(payload, dict):
        return None
    value = payload.get(_CI_FAILURE_COALESCE_KEY_FIELD)
    return str(value) if value else None


def _is_terminal_status(status: str) -> bool:
    """Whether ``status`` ends the run (no further state transitions)."""
    return status in TERMINAL_STATUSES


def _is_failure_bucket_status(status: str) -> bool:
    """Whether ``status`` counts toward the per-day failed bucket in run stats."""
    return status in _FAILURE_BUCKET_STATUSES


def _is_failure_reason_status(status: str) -> bool:
    """Whether ``status`` can carry a failure reason in run stats."""
    return status in _FAILURE_REASON_STATUSES


#: FAR-707 — the ``benign`` run-classification value (a BUSINESS-EXPECTED
#: terminal outcome: an explicit per-pipeline benign signature matched the
#: run's error_code/error_detail). Held as a LITERAL rather than an import of
#: ``core.pipeline_engine.classify.RunClassificationValue`` because this module
#: is the db layer and the classifier import must stay off the CRUD hot path —
#: the same lockstep convention ``_write_unclassified_classification`` uses for
#: the ``unclassified`` marker. The anti-drift test in test_run_classification.py
#: pins the two spellings together.
_RUN_CLASSIFICATION_BENIGN = "benign"


def _is_benign_run(run: Run) -> bool:
    """FAR-707 — whether the run's terminal classification marks it business-expected.

    Benign runs are NOT failures: they are dropped from the stats failure
    buckets, the failure-reason cluster breakdown, and the success-rate
    denominator. Defensive on the JSON column (a legacy/partial row may hold
    anything): a non-dict record or a missing ``value`` is NOT benign, so the
    historical counting keeps applying until a real record exists.
    """
    record = getattr(run, "run_classification", None)
    if not isinstance(record, dict):
        return False
    return record.get("value") == _RUN_CLASSIFICATION_BENIGN


def _benign_case_sum() -> Any:
    """SQL ``SUM(...)`` of the per-day benign count for the Postgres stats path.

    ``run_classification`` is JSON/JSONB on the supported backends, so the
    ``["value"].as_string()`` accessor renders the dialect-correct extraction
    (``->>`` on Postgres) — the same ORM form ``core.rollback_thresholds``
    already uses against this column.
    """
    return func.sum(case((Run.run_classification["value"].as_string() == _RUN_CLASSIFICATION_BENIGN, 1), else_=0))


#: SQL predicate excluding benign rows from a failure aggregate (Postgres stats
#: path). ``IS DISTINCT FROM`` (not ``!=``) so a NULL classification — a
#: terminal run whose record has not landed yet — is treated as NOT benign and
#: keeps counting, matching the ORM-side ``_is_benign_run`` default. A bare
#: ``!=`` would evaluate NULL and silently DROP those rows from the aggregate.
_NOT_BENIGN_PREDICATE = Run.run_classification["value"].as_string().is_distinct_from(_RUN_CLASSIFICATION_BENIGN)


def _is_valid_int_limit_value(value: Any) -> TypeGuard[int]:
    """Whether a settings_json value is a usable integer limit (never a bool)."""
    return not isinstance(value, bool) and isinstance(value, int)


def _input_hash(payload: dict[str, Any]) -> str:
    """Stable SHA-256 hex digest of a JSON-serialisable payload."""
    serialised = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(serialised.encode()).hexdigest()


def _strip_reserved_keys(input_payload: dict[str, Any]) -> dict[str, Any]:
    """Remove reserved system keys from ``input_payload`` before hash + storage.

    Reserved keys (``_work_item_id``, ``_modulo.work_item``,
    ``_feedback_correction``, ``_coalesce_key``,
    ``_ci_failure_coalesce_key``) are system-managed and must
    never be forgeable via webhook payloads or manual POST /runs bodies.
    Stripping centrally in ``create_run`` (the single chokepoint all paths
    funnel through) BEFORE the hash means an injected reserved key neither
    alters the run's hash nor reaches the stored payload. System data flows
    through explicit ``create_run`` kwargs, never ``input_payload``.

    ``_work_item_refs`` (FAR-794 slice 2a) is reserved but EXEMPT from the
    strip: it is the system-managed carrier for the run's canonical refs and
    must survive to the re-stamp step (which replaces any wire value with
    engine-canonicalised, engine-assigned entries — a forged key cannot
    escalate provenance, it can only be counted). A collision is recorded via
    the shadow-mode counter; the key itself is re-stamped or removed before
    the hash.
    """
    if WORK_ITEM_REFS_KEY in input_payload:
        notify_refs_shadow_strip_hit("input_payload")
    return {k: v for k, v in input_payload.items() if k == WORK_ITEM_REFS_KEY or (k not in _RESERVED_INPUT_PAYLOAD_KEYS and k != ONBOARDING_IDEMPOTENCY_KEY_FIELD)}


def _scrub_run_input_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Scrub credentials before the input payload is hashed or persisted."""
    try:
        return scrub_capture_payload(payload)
    except Exception:
        _log.warning("run.input_payload_scrub_failed")
        return capture_tombstone_payload()


async def _load_registered_guardrail_capabilities(
    session: AsyncSession,
    org_id: uuid.UUID,
    definitions: list[Any],
) -> dict[str, bool | None]:
    """Build the registered-capability map for conformance enforcement (item 7 "Plus").

    A block- or escalate-action guardrail's ``required_capabilities`` is
    checked against the org's registered surfaces at dispatch time — here the
    active EnvironmentProfiles' ``capabilities_json``. Confirmed-present
    capabilities map True; everything else resolves to None (unreadable) so
    the fail-closed conformance derivation blocks (absent AND unknown both
    block). Only queried when at least one block/escalate-action guardrail
    carries a conformance claim, so the hot path stays free of the extra query.
    """
    # nosemgrep: python-duplicate-string-literal -- pre-existing duplicate literal; baseline span shifted by this change
    needs_conformance = any(d.config.get("action") in ("block", "escalate") and (d.config.get("required_capabilities") or []) for d in definitions)
    if not needs_conformance:
        return {}
    from farna.db.models.environment_profile import EnvironmentProfile

    profiles = (
        (
            await session.execute(
                select(EnvironmentProfile).where(
                    EnvironmentProfile.organisation_id == org_id,
                    EnvironmentProfile.deleted_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )
    registered: dict[str, bool | None] = {}
    for profile in profiles:
        for capability in profile.capabilities_json or []:
            registered[str(capability)] = True
    return registered


# Dedicated v5 namespace for floor work-item ids — DISTINCT from the journey
# canonical namespace so a floor chain anchor can never collide with a
# canonical journey id.
_FLOOR_NAMESPACE = uuid.UUID("4a1c3f6d-9e4b-4a1e-b5d2-3f7c8a9b0c1d")


def _floor_work_item_id(org_id: uuid.UUID, run_id: uuid.UUID) -> uuid.UUID:
    """Deterministic floor work-item id for a fresh run (no parent to adopt).

    Pure-Python, no DB round-trip — a stable function of (org, run) so the
    chain anchor is set exactly once at create and is reproducible.
    """
    return uuid.uuid5(_FLOOR_NAMESPACE, f"run:{org_id}:{run_id}")


async def _adopt_parent_work_item_id(
    session: AsyncSession,
    org_id: uuid.UUID,
    parent_run_id: uuid.UUID,
) -> uuid.UUID | None:
    """Adopt the parent run's ``work_item_id`` (agent_signal / correction children).

    Org-scoped RLS lookup wrapped in its own SAVEPOINT so a lookup failure
    rolls back only the read and cannot poison the caller's transaction.
    Returns ``None`` when the parent is missing or has no ``work_item_id``.
    """
    try:
        async with session.begin_nested():
            result = await session.execute(select(Run.work_item_id).where(Run.id == parent_run_id, Run.organisation_id == org_id))
            return result.scalar_one_or_none()
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.exception("work_item adoption lookup failed for parent run %s", parent_run_id)
        return None


async def _resolve_work_item_id(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    run_id: uuid.UUID,
    parent_run_id: uuid.UUID | None,
    explicit: uuid.UUID | None,
) -> uuid.UUID | None:
    """Resolve the run's ``work_item_id``: explicit > adopted-from-parent > floor.

    The chain anchor is written ONCE at create and never mutated afterwards.
    """
    if explicit is not None:
        return explicit
    if parent_run_id is not None:
        adopted = await _adopt_parent_work_item_id(session, org_id, parent_run_id)
        if adopted is not None:
            return adopted
    return _floor_work_item_id(org_id, run_id)


def _entry_unknown_source(entry: Any, force_source: str | None) -> bool:
    """True when a sent entry's wire ``source`` disagrees with the assignment."""
    if force_source is None or not isinstance(entry, dict):
        return False
    wire_source = entry.get("source")
    return wire_source is not None and wire_source != force_source


def _canonical_entry(entry: Any, force_source: str | None) -> dict[str, Any] | None:
    """Validate one raw ref entry; None when malformed (dropped with a warning)."""
    try:
        if force_source is not None:
            return validate_ref_entry(entry, force_source=force_source)
        return validate_ref_entry(entry)
    except (ValueError, TypeError) as exc:
        _log.warning("dropping invalid work-item ref entry: %s", exc)
        return None


def _validated_ref_entries(
    entries: list[dict[str, Any]],
    force_source: str | None,
) -> tuple[list[dict[str, Any]], int, int]:
    """Validate every raw entry; returns ``(canonical, unknown_source, malformed)``."""
    canonical: list[dict[str, Any]] = []
    unknown_source = 0
    malformed = 0
    for entry in entries:
        if _entry_unknown_source(entry, force_source):
            unknown_source += 1
        validated = _canonical_entry(entry, force_source)
        if validated is None:
            malformed += 1
        else:
            canonical.append(validated)
    return canonical, unknown_source, malformed


def _notify_canonicalise_ref_events(
    force_source: str,
    unknown_source: int,
    malformed: int,
    canonical_count: int,
) -> None:
    """Emit the lifecycle_refs counts for one forced-source canonicalisation."""
    if unknown_source:
        notify_refs_event(REFS_EVENT_UNKNOWN_SOURCE, count=unknown_source)
    if malformed:
        notify_refs_event(REFS_EVENT_MALFORMED, count=malformed)
    if canonical_count:
        notify_refs_event(REFS_EVENT_ASSIGNED_SOURCE, source=force_source, count=canonical_count)


def _canonicalise_ref_entries(
    entries: list[dict[str, Any]] | None,
    *,
    force_source: str | None = None,
) -> list[dict[str, Any]] | None:
    """Canonicalise + validate a list of raw work-item ref entries.

    Each entry goes through ``validate_ref_entry`` (canonical kind + ref, valid
    source/status). A malformed entry is dropped with a warning — the stamp is
    best-effort and must never abort run creation. Returns ``None`` for an
    empty/None input.

    FAR-794 slice 2a intake mode (*force_source* set): the wire ``source`` is
    NEVER trusted — every surviving entry is re-stamped with the
    engine-assigned source for the channel, and the wire's disagreement with
    the assignment (``refs_unknown_source_submissions``) plus the malformed
    drops (``refs_malformed``) are counted through the lifecycle_refs event
    hook. The final assigned-source total (``refs_by_source``) is emitted once
    for the surviving set.
    """
    if not entries:
        return None
    canonical, unknown_source, malformed = _validated_ref_entries(entries, force_source)
    if force_source is not None:
        _notify_canonicalise_ref_events(force_source, unknown_source, malformed, len(canonical))
    return canonical or None


def _harvest_wire_refs(stored_payload: dict[str, Any]) -> list[dict[str, Any]] | None:
    """Harvest caller-supplied refs from a run-creation payload (FAR-794 slice 2a).

    Supply channels, in precedence order: the reserved system carrier
    ``_work_item_refs`` (a trigger ``payload_mapping`` can never target it, but
    the strip exemption lets an explicit body value reach this point where it
    is re-stamped) > the unprefixed ``work_item_refs`` wire alias. Returns
    ``None`` when neither channel supplied a list.
    """
    for key in (WORK_ITEM_REFS_KEY, WIRE_REFS_ALIAS_KEY):
        value = stored_payload.get(key)
        if isinstance(value, list):
            return value
    return None


def _merge_rank_guarded_refs(
    existing: list[dict[str, Any]] | None,
    incoming: list[dict[str, Any]] | None,
) -> list[dict[str, Any]] | None:
    """Rank-guarded union of two canonical ref lists (FAR-794 slice 2a).

    Keyed by canonical ``(kind, ref)``; the entry with the HIGHER provenance
    rank wins (``agent < derived < caller`` — provenance never downgrades).
    On a rank tie the EXISTING entry is kept (first-seen wins). Entries that
    are not well-formed dicts with kind+ref are ignored. Returns ``None`` when
    the union is empty.
    """
    best: dict[tuple[str, str], tuple[int, dict[str, Any]]] = {}
    for raw_entry in list(existing or []) + list(incoming or []):
        if not isinstance(raw_entry, dict) or not raw_entry.get("kind") or not raw_entry.get("ref"):
            continue
        entry = normalise_ref_entry(raw_entry)
        key = (str(entry["kind"]), str(entry["ref"]))
        rank = _SOURCE_RANK.get(str(entry.get("source", "")), 0)
        current = best.get(key)
        if current is None or rank > current[0]:
            best[key] = (rank, entry)
    if not best:
        return None
    return sort_canonical_refs([entry for _, entry in best.values()])


# Rank-guarded create-time journey upsert (FAR-794 slice 2a). Mint semantics
# are preserved for everything the finalise path owns (``latest_*``,
# ``run_count`` are NOT in the column list); the ONLY conflict-arm write is a
# rank-guarded ``provenance`` upgrade: ``agent(0) < derived(1) < caller(2)``,
# never a downgrade, unknown/NULL legacy values rank lowest (ELSE 0).
# ``first_seen_source`` is deliberately absent from the DO UPDATE arm — it is
# written only on INSERT and immutable afterwards. The rank CASE is inlined
# (no SQL functions) so the statement is portable across Postgres and SQLite.
# Parameters are bound per-row (:id0, :kind0, ...) — the assembled string
# carries only bind placeholders, never values (parameterised-SQL rule).
_HYDRATE_UPSERT_PREFIX = "INSERT INTO journeys (id, organisation_id, kind, ref, canonical_work_item_id, provenance, first_seen_source, created_at, updated_at) VALUES "
_HYDRATE_UPSERT_SUFFIX = (
    " ON CONFLICT (organisation_id, kind, ref) DO UPDATE SET "
    "provenance = CASE "
    "WHEN (CASE excluded.provenance WHEN 'caller' THEN 2 WHEN 'derived' THEN 1 WHEN 'agent' THEN 0 ELSE 0 END) "
    "> (CASE journeys.provenance WHEN 'caller' THEN 2 WHEN 'derived' THEN 1 WHEN 'agent' THEN 0 ELSE 0 END) "
    "THEN excluded.provenance ELSE journeys.provenance END "
    # FAR-795 slice C — dismissal suppression at the upsert predicate: a
    # dismissed (tombstone) row is never re-minted or re-stamped by ANY
    # source (agent / derived / caller) on ANY path. This is the
    # authoritative gate at the single create-time mint chokepoint — no
    # prior-read can circumvent it (an operator restore is the ONLY way the
    # row becomes writable again).
    "WHERE journeys.dismissed_at IS NULL"
)
_HYDRATE_VALUES_TEMPLATE = "(:id{i}, :org_id, :kind{i}, :ref{i}, :canonical_id{i}, :prov{i}, :prov{i}, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"

# Only caller/derived refs mint journey rows at create time by default.
# ``agent`` refs (node emissions / reported claims) are stored on the run but
# never mint — minting stays owned by engine-assigned provenance (FAR-794
# slice 2a) — UNLESS the org-scoped agent-minting flag (FAR-795) is enabled,
# in which case ``agent`` joins the mintable set (rank 0 — the upsert's
# rank-guarded conflict arm keeps provenance upgrades monotonic).
_MINTABLE_SOURCES: frozenset[str] = frozenset({"caller", "derived"})
_AGENT_SOURCE = "agent"

# ── Org-scoped agent-minting flag (FAR-795 slice B, db-layer mirror) ────────
# The flag key lives in ``Organisation.settings_json`` — the same JSONB
# surface ``farna.core.runtime_config.org_flags`` reads. The db layer cannot
# import core (the ``db-does-not-import-core`` import-linter contract), so the
# read is mirrored here with the SAME resolution rules: strictly ``True``
# (json bool) enables, everything else disables, ANY read error fail-closes
# to OFF, and a short in-process TTL caches the value so the create-time
# hydrate gate stays cheap. Mirror duplicates are a deliberate layering
# precedent (see ``_RUN_IDEMPOTENCY_REF_RE``).
_AGENT_MINT_FLAG_KEY = "work_item_agent_minting_enabled"
_AGENT_MINT_FLAG_CACHE_TTL_SECONDS = 30.0
_agent_mint_flag_cache: dict[uuid.UUID, tuple[bool, float]] = {}


def clear_agent_mint_flag_cache() -> None:  # vulture: ignore (test isolation)
    """Drop the cached agent-minting flag values (test isolation)."""
    _agent_mint_flag_cache.clear()


async def _agent_minting_enabled(session: AsyncSession, org_id: uuid.UUID) -> bool:
    """Fail-closed read of the org's agent-sourced minting flag (FAR-795).

    Mirrors :func:`farna.core.runtime_config.org_flags.is_org_flag_enabled`
    byte-for-byte in semantics: only an explicit json ``True`` enables; a
    missing org, malformed settings, or a DB error all mean OFF. Agent minting
    must never be enabled while its enablement state is unknown.
    """
    try:
        cached = _agent_mint_flag_cache.get(org_id)
        if cached is not None and cached[1] > time.monotonic():
            return cached[0]
        org = await get_organisation(session, org_id)
        settings = org.settings_json if org is not None else None
        value = isinstance(settings, dict) and settings.get(_AGENT_MINT_FLAG_KEY) is True
        _agent_mint_flag_cache[org_id] = (value, time.monotonic() + _AGENT_MINT_FLAG_CACHE_TTL_SECONDS)
        return value
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.exception("agent_mint_flag.read_failed_fail_closed", extra={"org_id": str(org_id)})
        _agent_mint_flag_cache.pop(org_id, None)
        return False


# Observability event names emitted through the ``lifecycle_refs`` counter
# hook (the db layer cannot import core, so the OTel counters live in
# ``farna.core.lifecycle_map.reconcile``, whose sink keys on these strings).
_REFS_EVENT_AGENT_MINTED = "agent_minted"
_REFS_EVENT_AGENT_MINT_SUPPRESSED = "agent_mint_suppressed_by_flag"
# FAR-795 budget cap: agent mints denied by the per-org budget (must match the
# ``REFS_EVENT_AGENT_MINT_BUDGET_EXCEEDED`` sink key in
# ``farna.core.lifecycle_map.reconcile``).
_REFS_EVENT_AGENT_MINT_BUDGET_EXCEEDED = "agent_mint_budget_exceeded"


async def _hydrate_journeys(session: AsyncSession, org_id: uuid.UUID, refs: list[dict[str, Any]] | None) -> None:
    """Mint journey rows for the run's canonical work-item refs (create-time).

    ``INSERT ... ON CONFLICT (organisation_id, kind, ref) DO UPDATE`` with a
    rank-guarded ``provenance`` upgrade — MINT-ONLY for everything else:
    ``latest_*`` / ``run_count`` are owned by the finalise path (FAR-143) and
    are never touched here. ``caller``/``derived``-sourced entries are always
    minted; ``agent``-sourced entries are minted ONLY when the org-scoped
    agent-minting flag (FAR-795) is enabled — fail-closed, so an unknown
    enablement state means OFF. Duplicates of the same canonical
    ``(kind, ref)`` are collapsed in Python to the highest-rank entry first —
    Postgres rejects two ON CONFLICT updates to the same row within one
    statement, so the batch must arrive deduplicated. Wrapped in its own
    SAVEPOINT and fail-open: a journey write failure logs + continues — a
    lost create-stamp is recoverable at finalise via the deterministic
    canonical id. A journey write failure must NEVER abort ``create_run``.
    """
    if not refs:
        return
    mintable = [e for e in refs if isinstance(e, dict) and e.get("source") in _MINTABLE_SOURCES]
    agent_mint_enabled, agent_minted, _, newly = await _compute_agent_mint_plan(session, org_id, refs)
    mintable = mintable + newly
    if not mintable:
        return
    deduped: dict[tuple[str, str], dict[str, Any]] = {}
    for entry in mintable:
        key = (str(entry["kind"]), str(entry["ref"]))
        current = deduped.get(key)
        if current is None or _SOURCE_RANK.get(str(entry["source"]), 0) > _SOURCE_RANK.get(str(current["source"]), 0):
            deduped[key] = entry
    rows = sort_canonical_refs(list(deduped.values()))
    try:
        async with session.begin_nested():
            # Hex-form UUID bindings for the raw INSERT — the portable form
            # that matches both Postgres (accepts 32-hex uuid input) and
            # SQLite (the Uuid type stores 32-char hex).
            params: dict[str, Any] = {"org_id": org_id.hex}
            values: list[str] = []
            for i, entry in enumerate(rows):
                values.append(_HYDRATE_VALUES_TEMPLATE.format(i=i))
                params[f"id{i}"] = uuid.uuid4().hex
                params[f"kind{i}"] = entry["kind"]
                params[f"ref{i}"] = entry["ref"]
                params[f"canonical_id{i}"] = canonical_work_item_id(org_id, entry["kind"], entry["ref"]).hex
                params[f"prov{i}"] = entry["source"]
            await session.execute(text(_HYDRATE_UPSERT_PREFIX + ", ".join(values) + _HYDRATE_UPSERT_SUFFIX), params)
        if agent_mint_enabled and agent_minted:
            notify_refs_event(_REFS_EVENT_AGENT_MINTED, count=agent_minted)
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.exception("journey hydration failed for org %s", org_id)


async def _compute_agent_mint_plan(
    session: AsyncSession,
    org_id: uuid.UUID,
    refs: list[dict[str, Any]] | None,
) -> tuple[bool, int, int, list[dict[str, Any]]]:
    """Compute the agent-mint plan for create-time refs (FAR-795).

    Returns ``(agent_mint_enabled, agent_minted, agent_suppressed, newly)`` where
    ``newly`` is the list of agent entries to fold into the mintable batch. The
    org flag is fail-closed; a freshly-minted agent journey counts only when its
    canonical row is missing AND the per-org budget clears (fail-open to counting
    all as mints). Dismissed tombstone rows are DISMISSAL-suppressed (counted
    separately) and excluded from ``newly``.
    """
    agent_entries = [e for e in (refs or []) if isinstance(e, dict) and e.get("source") == _AGENT_SOURCE]
    if not agent_entries:
        return False, 0, 0, []
    if not await _agent_minting_enabled(session, org_id):
        notify_refs_event(_REFS_EVENT_AGENT_MINT_SUPPRESSED, count=len(agent_entries))
        return False, 0, len(agent_entries), []
    probe_pairs, dismissed_pairs = await _probe_agent_journey_pairs(session, org_id, agent_entries)
    newly = [e for e in agent_entries if (str(e["kind"]), str(e["ref"])) not in probe_pairs]
    agent_minted = len(newly)
    agent_suppressed = len(agent_entries) - len(newly)
    if dismissed_pairs:
        newly, agent_minted = _drop_dismissed_agent_entries(newly, dismissed_pairs, agent_minted)
    newly, agent_minted = await _consume_agent_mint_budget_or_drop(session, org_id, newly, agent_minted)
    return True, agent_minted, agent_suppressed, newly


async def _probe_agent_journey_pairs(
    session: AsyncSession,
    org_id: uuid.UUID,
    agent_entries: list[dict[str, Any]],
) -> tuple[set[tuple[str, str]], set[tuple[str, str]]]:
    """Probe the agent refs' canonical journey rows (FAR-795 existence check).

    Returns ``(existing_pairs, dismissed_pairs)``. Fail-open: a failed probe
    yields two empty sets, which the caller reads as "every entry is fresh" —
    an unreadable existence check must never deny a legitimate agent mint.
    """
    try:
        fresh_pairs = [(str(e["kind"]), str(e["ref"])) for e in agent_entries]
        result = await session.execute(
            select(Journey.kind, Journey.ref, Journey.dismissed_at).where(
                Journey.organisation_id == org_id,
                or_(*((Journey.kind == k) & (Journey.ref == r) for k, r in fresh_pairs)),
            )
        )
        probe_rows = result.all()
        existing_pairs = {(str(r[0]), str(r[1])) for r in probe_rows if r[2] is None}
        dismissed_pairs = {(str(r[0]), str(r[1])) for r in probe_rows if r[2] is not None}
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.exception("journey agent-mint existence probe failed for org %s", org_id)
        return set(), set()
    return existing_pairs, dismissed_pairs


def _drop_dismissed_agent_entries(
    newly: list[dict[str, Any]],
    dismissed_pairs: set[tuple[str, str]],
    agent_minted: int,
) -> tuple[list[dict[str, Any]], int]:
    """Drop tombstoned entries from the fresh-mint batch (FAR-795 slice C).

    Agent entries whose canonical row is a tombstone are DISMISSAL-suppressed,
    not flag-suppressed — counted separately, never as minted, and dropped from
    the batch (the row's conflict arm would refuse the write anyway).
    """
    dropped = [e for e in newly if (str(e["kind"]), str(e["ref"])) in dismissed_pairs]
    remaining = [e for e in newly if (str(e["kind"]), str(e["ref"])) not in dismissed_pairs]
    if dropped:
        notify_refs_event(REFS_EVENT_DISMISSAL_SUPPRESSED, count=len(dropped))
    return remaining, agent_minted - len(dropped)


async def _consume_agent_mint_budget_or_drop(
    session: AsyncSession,
    org_id: uuid.UUID,
    newly: list[dict[str, Any]],
    agent_minted: int,
) -> tuple[list[dict[str, Any]], int]:
    """Gate the fresh agent mints on the per-org budget (FAR-795 budget cap).

    Fresh agent mints must clear the per-org budget before they are written.
    ``consume_agent_mint_budget`` is fail-open internally (errors / guard
    outage allow), so only a genuine within-window over-spend denies — and then
    the fresh agent mints are suppressed exactly like the flag-OFF path.
    """
    if agent_minted <= 0:
        return newly, agent_minted
    from farna.core.runtime_config.mint_budget import consume_agent_mint_budget

    if await consume_agent_mint_budget(session, org_id, n=agent_minted):
        return newly, agent_minted
    notify_refs_event(_REFS_EVENT_AGENT_MINT_BUDGET_EXCEEDED, count=agent_minted)
    return [], 0


_ATOMIC_RUN_NUMBER_SQL = text(
    "INSERT INTO run_number_counters (organisation_id, next_run_number) "
    "VALUES (:org_id, (SELECT COALESCE(MAX(run_number), 0) + 1 FROM runs WHERE organisation_id = :org_id)) "
    "ON CONFLICT (organisation_id) "
    "DO UPDATE SET next_run_number = CASE "
    "WHEN run_number_counters.next_run_number + 1 > "
    "(SELECT COALESCE(MAX(run_number), 0) + 1 FROM runs WHERE organisation_id = :org_id) "
    "THEN run_number_counters.next_run_number + 1 "
    "ELSE (SELECT COALESCE(MAX(run_number), 0) + 1 FROM runs WHERE organisation_id = :org_id) "
    "END "
    "RETURNING next_run_number"
)

_MAX_RUN_NUMBER_SQL = text("SELECT COALESCE(MAX(run_number), 0) + 1 FROM runs WHERE organisation_id = :org_id")


async def _allocate_run_number(session: AsyncSession, org_id: uuid.UUID) -> int:
    """Allocate the next ``run_number`` for *org_id* (FAR-168).

    Postgres uses a per-org atomic counter (``run_number_counters``) via
    ``INSERT ... ON CONFLICT DO UPDATE ... RETURNING``: concurrent creates in
    the same org serialize on the counter row and can never collide on
    ``uq_runs_org_run_number`` (the old ``MAX(run_number)+1`` raced under
    concurrent trigger dispatches — one transaction rolled back, the trigger
    missed a cycle and SAQ retried). Migration 0093 seeds the counter from the
    current ``MAX(run_number)`` per org so existing sequences continue without
    collision.

    The counter is self-healing on BOTH paths:

    * **No counter row yet** — the INSERT seed is
      ``COALESCE(MAX(run_number), 0) + 1`` from the ``runs`` table rather than a
      hardcoded ``1``, so orgs whose runs predate the counter (raw inserts that
      bypass ``create_run``, or an org created before migration 0093 without a
      seeded counter row) continue their existing sequence instead of colliding
      on ``run_number = 1``.
    * **Stale counter row** — a raw insert that bypasses the counter can leave
      the existing row behind ``MAX(run_number)``. The ``DO UPDATE`` takes the
      greater of ``counter + 1`` and ``MAX(run_number) + 1`` (via a portable
      ``CASE`` — ``GREATEST`` is not available on SQLite) so a counter that
      drifted below the actual max catches up instead of re-allocating an
      already-used number.

    The generic backend (SQLite, test-only) falls back to ``MAX(run_number)+1`` — a
    documented divergence: it is single-writer in practice and does not share
    the same upsert semantics. The visible contract is unchanged: ``run_number``
    is per-org, sequential, unique.
    """
    dialect = await _get_dialect_name(session)
    if dialect == "postgresql":
        result = await session.execute(
            _ATOMIC_RUN_NUMBER_SQL,
            # ``org_id.hex`` — portable UUID binding (see the org-guard comment).
            {"org_id": org_id.hex},
        )
        return int(result.scalar_one() or 1)
    result = await session.execute(_MAX_RUN_NUMBER_SQL, {"org_id": org_id.hex})
    return int(result.scalar_one() or 1)


async def _ensure_org_not_deleted(session: AsyncSession, org_id: uuid.UUID) -> None:
    """Soft-deleted-org guard (follow-up gap from the reconcile delivery).

    A run must never be created in an org whose deletion flow has set
    ``status='deleted'`` (or in a hard-deleted org — no row). Trigger-initiated
    runs already fail via ``ensure_triggers_resumable`` (a non-active status is
    treated as paused); this covers MANUAL runs (``trigger_id=None`` / exempt
    types) that bypass the pause gate. Read the status directly (never the ORM
    identity map) so a freshly toggled row is observed, mirroring
    ``org_is_paused``. Raised as ``OrgDeletedError`` (not ValueError) so
    routes/cron callers can map it to a structured 4xx instead of a generic
    500.
    """
    org_status_result = await session.execute(
        text("SELECT status FROM organisations WHERE id = :oid"),
        # ``org_id.hex`` (not ``str``) for raw text() UUID comparisons: SQLite's
        # Uuid type stores 32-char hex and never matches a dashed ``str(uuid)``;
        # Postgres accepts the bare 32-hex form as valid uuid input, so the
        # binding is portable across the supported backends.
        {"oid": org_id.hex},
    )
    org_status = org_status_result.scalar_one_or_none()
    if org_status is None or org_status == "deleted":
        raise OrgDeletedError(org_id=org_id, deleted=org_status == "deleted")


def _pipeline_not_runnable_state(
    *,
    archived_at: datetime | None,
    deleted_at: datetime | None,
    run_enabled: bool,
) -> str | None:
    """Return the lifecycle state that refuses a run, or ``None`` when runnable.

    The ONE place the set of not-runnable pipeline states is defined (FAR-1528,
    extended by FAR-1530). Extending it is a two-line change: add the condition
    here, add its column to the gate's SELECT below, and every run origin's
    ENFORCEMENT picks the new state up at once. ``run_enabled`` is REQUIRED
    (no default): a caller that forgets it fails loudly instead of silently
    reading a paused pipeline as runnable.

    Precedence: ``deleted`` outranks ``archived``, and ``archived`` outranks
    ``paused`` — a soft-deleted pipeline that was also archived reports the
    final state, and an archived pipeline that is also paused reports
    ``archived`` (archived already implies non-executing, so ``paused`` only
    speaks for a live, visible pipeline).

    ``run_enabled=False`` is the FAR-1530 Paused state: PRESENT, VISIBLE, but
    NON-EXECUTING. It is a PER-PIPELINE refusal, distinct from the org-level
    ``triggers_paused`` kill-switch (whose ``TriggersPausedError`` /
    ``PAUSE_SKIP_REASON`` envelope it must never reuse).

    "Every origin picks it up" describes enforcement, not the response shape.
    Each origin maps the refusal itself: REST/MCP answer 409 Conflict
    (``pipeline_not_runnable_http``), and the background fire origins (SAQ
    cron, polling, ongoing) plus the agent_signal child-run path turn it into a
    quiet typed skip (``PIPELINE_NOT_RUNNABLE_SKIP_REASON``) instead of a
    repeating job failure — state-agnostic, so ``paused`` flows through the
    existing mapping with no new vocabulary. Reachability also differs by
    state: a SOFT-DELETED pipeline is filtered out by ``SoftDeleteMixin`` before
    most callers get here, so REST/rerun typically 404 upstream and a
    webhook/replay can still 500 on its own missing-row path — the gate is what
    refuses every origin that can still SEE the row (notably archived AND
    paused pipelines, which both stay visible), not a guarantee that no origin
    fails before it.
    """
    if deleted_at is not None:
        return "deleted"
    if archived_at is not None:
        return "archived"
    if not run_enabled:
        return "paused"
    return None


async def _enforce_pipeline_state_gate(session: AsyncSession, pipeline_id: uuid.UUID, org_id: uuid.UUID) -> None:
    """Pipeline lifecycle state — the SINGLE authority gate (FAR-1528, FAR-1530).

    Refuses a run whose pipeline is archived (``archived_at IS NOT NULL``),
    soft-deleted (``deleted_at IS NOT NULL``), or Paused
    (``run_enabled = FALSE`` — FAR-1530: present and visible but
    non-executing). Manual runs, MCP triggers, webhooks, replay, cron,
    polling, agent_signal, slack, variant and correction runs all converge on
    ``create_run``, so the check lives HERE and only here — never add a
    per-path pipeline-state check upstream.

    Enforcement is uniform; the RESPONSE to the refusal is per-origin: REST /
    MCP map it to 409 Conflict (the state rides in the detail, so a paused
    pipeline reads as ``is paused``), while the three SAQ fire-job origins
    (cron, polling, ongoing) and the agent_signal child-run path catch it and
    return a quiet typed skip (``PIPELINE_NOT_RUNNABLE_SKIP_REASON`` — a
    state-agnostic reason, so ``paused`` needs NO new vocabulary value and no
    fire-job change) — a paused pipeline with a still-active trigger is a
    per-tick skip, never a job that fails forever. See ``farna.core.
    cron_helpers`` / ``trigger_engine.agent_signal`` for those handlers.

    Reads the columns directly (never the ORM identity map) so a freshly
    toggled row is observed, mirroring ``_ensure_org_not_deleted``; the raw
    ``text()`` binding uses ``pipeline_id.hex`` for the same cross-backend
    reason (SQLite's ``Uuid`` stores 32-char hex and never matches a dashed
    ``str(uuid)``; Postgres accepts the bare 32-hex form as uuid input).

    The explicit ``organisation_id = :org`` predicate restores RLS equivalence
    on backends where the raw ``text()`` read bypasses the ORM tenant filter:
    Postgres scopes this read through the ``rls_org_isolation`` policy, while
    the SQLite (test-only) backend only injects that filter into ORM statements. ``org_id`` is
    already a ``create_run`` parameter, so the bound value costs nothing and
    the ROW-ABSENT semantics below are unchanged (a row the session cannot see
    is absent, never a refusal).

    * Read failures PROPAGATE — a ``SQLAlchemyError`` here is never converted
      to ``PipelineNotRunnableError`` and never swallowed into "runnable"
      (fail closed by raising the read error itself).
    * ROW ABSENT is deliberately NOT a refusal: this gate owns lifecycle
      state, not existence. Existence is enforced downstream by the
      ``runs.pipeline_id`` RESTRICT FK (a ghost-pipeline INSERT fails loudly
      as an ``IntegrityError``) and upstream by every caller's entry filter
      (``get_pipeline`` / snapshot creation 404 first); a row that is merely
      invisible to a non-member RLS session must not be refused here either —
      that would change team-visibility behaviour beyond FAR-1528's scope.
      The absence is logged so it stays diagnosable.

    TOCTOU note (same accepted bounded race as the pause gate): a run whose
    gate read ``not paused`` and whose INSERT commits after a concurrent
    pause lands is an "in-flight before pause" run. Deliberately no row
    locks.
    """
    pipeline_state_result = await session.execute(
        text("SELECT archived_at, deleted_at, run_enabled FROM pipelines WHERE id = :pid AND organisation_id = :org"),
        {"pid": pipeline_id.hex, "org": org_id.hex},
    )
    row = pipeline_state_result.first()
    if row is None:
        _log.warning("create_run.pipeline_row_absent pipeline=%s", pipeline_id)
        return
    archived_at, deleted_at, run_enabled = row
    state = _pipeline_not_runnable_state(
        archived_at=archived_at,
        deleted_at=deleted_at,
        run_enabled=bool(run_enabled),
    )
    if state is not None:
        raise PipelineNotRunnableError(pipeline_id=pipeline_id, state=state)


async def _enforce_snapshot_ownership_gate(session: AsyncSession, *, snapshot_id: uuid.UUID, pipeline_id: uuid.UUID) -> None:
    result = await session.execute(select(PipelineSnapshot.pipeline_id).where(PipelineSnapshot.id == snapshot_id))
    owning_pipeline_id = result.scalar_one_or_none()
    if owning_pipeline_id is not None and owning_pipeline_id != pipeline_id:
        raise SnapshotPipelineMismatchError(pipeline_id=pipeline_id)


async def _read_guardrails_kill_switch(session: AsyncSession, org_id: uuid.UUID) -> bool:
    """Guardrails kill-switch (FAR-223 item 9) — pinned at run start.

    Pinned alongside the guardrail rows, never re-read mid-run. When ON, every
    bound guardrail downgrades to observe (shadow-only). A read failure (column
    absent on an unmigrated DB during bluegreen) defaults to OFF — normal
    enforcement stays active, which is the fail-closed direction for a
    data-safety control.
    """
    try:
        ks_row = (
            await session.execute(
                text("SELECT guardrails_kill_switch FROM organisations WHERE id = :oid"),
                {"oid": org_id.hex},
            )
        ).scalar_one_or_none()
        if ks_row is not None:
            return bool(ks_row)
    except SQLAlchemyError:
        _log.warning("guardrails.kill_switch_read_unavailable", extra={"org_id": str(org_id)})
    return False


DEPLOYMENT_DRAIN_CONFIG_KEY = "deployment_drain"

#: Origins whose DRAINED creation is PERSISTED as a deferred run and
#: re-dispatched after the drain releases, because the fire is a one-shot event
#: with nobody present to retry it. Every other origin (``manual``,
#: ``rerun``, ``correction``) is answered with the typed
#: ``DeploymentDrainError`` refusal the caller can retry itself.
#:
#: Why these and not everything: a cron epoch's ``next_fire_at`` is advanced by
#: ``fire_due_triggers`` BEFORE the fire job runs (so a skipped fire is a
#: permanently lost epoch), a webhook delivery is acked ``paused`` and is never
#: re-delivered, an agent-signal child is dropped, and a Slack mention gets no
#: reply. An interactive caller, by contrast, is present and can retry, so a
#: clear 409 is better than a silently deferred surprise run minutes later.
DRAIN_DEFERRABLE_TRIGGER_TYPES = frozenset({"cron", "polling", "ongoing", "webhook", "agent_signal", "slack_app_mention", "observability_alert"})


async def _deployment_drain_defers(session: AsyncSession, snapshot_id: uuid.UUID, *, trigger_type: str) -> bool:
    """Decide what an active deployment drain does to this run creation.

    Returns ``True`` when the run must be PERSISTED with
    ``admission_deferred_at`` set and dispatched after the drain releases (a
    fire-originated origin, see :data:`DRAIN_DEFERRABLE_TRIGGER_TYPES`), and
    ``False`` when the run may proceed normally. Raises ``DeploymentDrainError``
    for an interactive origin, which is the caller-retryable refusal.

    Admission and drain activation take the same transaction-scoped advisory
    lock. The lock is acquired before reading the flag, so activation cannot
    commit between this decision and the caller's run insert. Only an exact
    ``active`` value of ``true`` refuses/defer anything, and an unreadable flag
    propagates (fail closed) rather than silently admitting a sandbox run.
    """
    from farna.db.models.system_config import SystemConfig

    await acquire_deployment_drain_lock(session)
    try:
        result = await session.execute(select(SystemConfig.value).where(SystemConfig.key == DEPLOYMENT_DRAIN_CONFIG_KEY))
    except SQLAlchemyError:
        _log.exception("create_run.deployment_drain_read_failed")
        raise
    value = result.scalar_one_or_none()
    if not isinstance(value, dict) or value.get("active") is not True:
        return False
    snapshot = (await session.execute(select(PipelineSnapshot.graph_json).where(PipelineSnapshot.id == snapshot_id))).scalar_one_or_none()
    if not _graph_contains_sandbox_agent(snapshot):
        return False
    if trigger_type in DRAIN_DEFERRABLE_TRIGGER_TYPES:
        return True
    raise DeploymentDrainError


async def _enforce_pause_gate(
    session: AsyncSession,
    org_id: uuid.UUID,
    *,
    trigger_id: uuid.UUID | None,
    trigger_type: str,
) -> None:
    """Org-wide pause kill-switch — the SINGLE authority gate.

    Gate for trigger-initiated runs (webhook, replay, cron, polling,
    agent_signal). Manual runs (POST /runs, MCP trigger_pipeline), test_trigger
    (manual trigger), feedback correction, and variant runs pass
    (trigger_id None or an exempt type). A NEW trigger type defaults to PAUSED
    (fail-closed) unless explicitly added to PAUSE_EXEMPT_TRIGGER_TYPES AND it
    passes trigger_id.

    Accepted bounded TOCTOU: a run whose gate read ``not paused`` and whose
    INSERT commits after the toggle UPDATE lands is an "in-flight before pause"
    run — benign, matches GitHub disable-workflow semantics. Deliberately NO
    row locks (reviewed decision). Read failures PROPAGATE — a DB error is
    never fabricated into "paused". ``create_run`` calls
    ``ensure_triggers_resumable`` (farna.db.settings_resolver), which raises
    ``TriggersPausedError`` (farna.core.exceptions); that db->core edge is
    exempted under the ``db-does-not-import-core`` contract in ``.importlinter``.
    """
    if trigger_id is None or trigger_type in PAUSE_EXEMPT_TRIGGER_TYPES:
        return
    from farna.db.settings_resolver import ensure_triggers_resumable

    await ensure_triggers_resumable(session, org_id, trigger_id=trigger_id, trigger_type=trigger_type)


@dataclass
class _GuardrailInterception:
    """Carried state from the ingestion-edge guardrail interception pass."""

    payload: dict[str, Any]
    results: list[Any]
    redactions: list[Any]
    blocked: bool
    block_message: str
    blocking_check_name: str
    observed_by_check: dict[uuid.UUID, bool]
    summary_json: dict[str, int] | None
    # FAR-2054: how many output-point guardrails are bound for this run (the
    # node-output seam's coverage input). Zero on every early-return path.
    output_guardrail_count: int = 0


@dataclass
class _InterceptionRequest:
    """Grouped inputs for the ingestion-edge guardrail interception pass."""

    org_id: uuid.UUID
    pipeline_id: uuid.UUID
    run_id: uuid.UUID
    payload: dict[str, Any]
    is_replay: bool | None
    snapshot_id: uuid.UUID
    guardrails_kill_switch: bool


@dataclass
class _GuardrailPassRequest:
    """Inputs for one guardrail interception pass."""

    org_id: uuid.UUID
    guardrail_defs: list[Any]
    payload: dict[str, Any]
    is_replay: bool | None
    skipped_guardrails: list[Any]
    any_guarding: bool
    detection_only: bool


def _has_guardrail_work(
    guardrail_rows: list[Any],
    pinned_defs: list[Any],
    skipped_guardrails: list[Any],
    guardrail_blocked: bool,
) -> bool:
    """Whether any bound guardrail row, pinned def, skip, or block needs evaluation."""
    return bool(guardrail_rows or pinned_defs or skipped_guardrails or guardrail_blocked)


def _has_pinned_guardrail_set(
    snap_pins: list[dict[str, Any]] | None,
    saved_fingerprint: str | None,
) -> bool:
    """A snapshot carries a pinned set when pins exist OR a fingerprint was saved.

    A saved fingerprint marks a PINNED snapshot even when its stored pin list is
    empty (a zeroed set is a tamper, not a legacy no-pin snapshot — FAR-309 PR B).
    """
    return bool(snap_pins or saved_fingerprint is not None)


def _pin_fingerprint_mismatch(saved_fingerprint: str | None, recomputed: str | None) -> bool:
    """A saved fingerprint that disagrees with the recomputed pins is a tamper."""
    return saved_fingerprint is not None and recomputed != saved_fingerprint


def _is_valid_pin_entry(entry: Any) -> bool:
    """A pin entry must be a dict carrying a non-empty ``name``."""
    return isinstance(entry, dict) and bool(entry.get("name"))


async def _load_snapshot_guardrail_pins(
    session: AsyncSession,
    org_id: uuid.UUID,
    snapshot_id: uuid.UUID,
) -> tuple[list[dict[str, Any]] | None, str | None]:
    """Read a snapshot's pinned guardrail set + fingerprint (fail-open).

    Column/table absent on an unmigrated DB during bluegreen (or a backend that
    cannot resolve the column) → ``(None, None)`` so the replay falls back to
    the live rows (pre-pinning behaviour).
    """
    try:
        snap_pin_row = (
            await session.execute(
                select(
                    PipelineSnapshot.guardrail_pins_json,
                    PipelineSnapshot.guardrail_pins_fingerprint,
                ).where(PipelineSnapshot.id == snapshot_id)
            )
        ).one_or_none()
        if snap_pin_row is not None:
            return snap_pin_row[0], snap_pin_row[1]
    except SQLAlchemyError:
        _log.warning("guardrails.pins_read_unavailable", extra={"org_id": str(org_id)})
    return None, None


async def _rebuild_pinned_guardrail_defs(
    *,
    org_id: uuid.UUID,
    run_id: uuid.UUID,
    snapshot_id: uuid.UUID,
    guardrail_rows: list[Any],
    snap_pins: list[dict[str, Any]] | None,
    saved_fingerprint: str | None,
) -> tuple[list[Any], list[Any], bool, str]:
    """Re-verify the pinned fingerprint and rebuild engine defs from the pins.

    A fingerprint mismatch fails CLOSED (blocked=True); soft-deleted or
    unreadable pins become GuardrailSkips (never a run failure). Returns
    ``(pinned_defs, skipped_guardrails, blocked, block_message)``.
    """
    from farna.core.guardrails import (
        GuardrailSkip,
        fingerprint_guardrail_pins,
        notify_guardrail_event,
        to_engine_definition_from_pin,
    )

    pinned_defs: list[Any] = []
    skipped_guardrails: list[GuardrailSkip] = []
    if not _has_pinned_guardrail_set(snap_pins, saved_fingerprint):
        return pinned_defs, skipped_guardrails, False, ""

    recomputed_fingerprint = fingerprint_guardrail_pins(snap_pins)
    if _pin_fingerprint_mismatch(saved_fingerprint, recomputed_fingerprint):
        block_message = "guardrail mechanism error: snapshot guardrail pin fingerprint mismatch"
        _log.error(
            "guardrails.pin_fingerprint_mismatch",
            extra={"org_id": str(org_id), "snapshot_id": str(snapshot_id)},
        )
        await notify_guardrail_event(
            org_id,
            "guardrail_enforcement_gap",
            {
                "guardrail": "<snapshot-pins>",
                "reason": "pin_fingerprint_mismatch",
                "detail": "snapshot guardrail pin fingerprint mismatch at run start",
                "snapshot_id": str(snapshot_id),
                "run_id": str(run_id),
            },
            run_id=run_id,
        )
        return pinned_defs, skipped_guardrails, True, block_message

    if not snap_pins:
        return pinned_defs, skipped_guardrails, False, ""

    live_by_name = {row.name: row for row in guardrail_rows}
    for entry in snap_pins:
        if not _is_valid_pin_entry(entry):
            continue
        name = str(entry["name"])
        if name not in live_by_name:
            skipped_guardrails.append(GuardrailSkip(name=name, reason="soft_deleted"))
            continue
        try:
            pinned_defs.append(to_engine_definition_from_pin(entry))
        except Exception:
            _log.exception("guardrails.pin_rebuild_error", extra={"guardrail": name})
            skipped_guardrails.append(GuardrailSkip(name=name, reason="soft_deleted", detail="pin unreadable"))
    return pinned_defs, skipped_guardrails, False, ""


# ---------------------------------------------------------------------------
# Policy-gate pin loading + fingerprint verification (FAR-967 chunk 10)
# ---------------------------------------------------------------------------


async def _load_snapshot_policy_gate_pins(
    session: AsyncSession,
    org_id: uuid.UUID,
    snapshot_id: uuid.UUID,
) -> tuple[list[dict[str, Any]] | None, str | None, int | None]:
    """Read a snapshot's pinned policy-gate set + fingerprint + version (fail-open).

    Returns ``(pins, fingerprint, snapshot_version)``.  Column/table absent
    on an unmigrated DB during bluegreen (or a backend that cannot resolve
    the column) → ``(None, None, None)`` so the run falls back to the live
    gates (pre-pinning behaviour).
    """
    try:
        row = (
            await session.execute(
                select(
                    PipelineSnapshot.policy_gate_pins_json,
                    PipelineSnapshot.policy_gate_pins_fingerprint,
                    PipelineSnapshot.snapshot_version,
                ).where(PipelineSnapshot.id == snapshot_id)
            )
        ).one_or_none()
        if row is not None:
            return row[0], row[1], row[2]
    except SQLAlchemyError:
        _log.warning(
            "policy_gates.pins_read_unavailable",
            extra={"org_id": str(org_id)},
        )
    return None, None, None


def _verify_policy_gate_pin_fingerprint(
    *,
    org_id: uuid.UUID,
    run_id: uuid.UUID,
    snapshot_id: uuid.UUID,
    snap_pins: list[dict[str, Any]] | None,
    saved_fingerprint: str | None,
    pipeline_id: uuid.UUID | None = None,
    snapshot_version: int | None = None,
) -> tuple[bool, str]:
    """Verify the policy-gate pin fingerprint at run start (§3.4, §6.1).

    Implements the three-case table:

    (i)   No pins + no fingerprint → fall back to pipeline's CURRENT live
          gates.  Returns ``(False, "")`` — no block.
    (ii)  Pins present (including empty list), no fingerprint → proceed
          WITHOUT verification (a bug that verifies anyway would spuriously
          block).  Returns ``(False, "")`` — no block.
    (iii) Pins + fingerprint present but mismatched → fail CLOSED, terminal
          and non-retryable.  Returns ``(True, block_message)``.

    A match (pins + fingerprint, recomputed == stored) also returns
    ``(False, "")`` — the pins are verified and trusted.

    The mismatch is TERMINAL (§3.4): the same snapshot deterministically
    mismatches again, so the block is per-run and the only remediation is a
    NEW run.  The user-facing message carries TRUNCATED digests (and names
    the pipeline + snapshot version when known); the FULL digests go to the
    log only.
    """
    from farna.core.check_engine.policy_gate import fingerprint_policy_gate_pins

    # Case (i): no pins, no fingerprint → fallback to live gates.
    if not snap_pins and saved_fingerprint is None:
        return False, ""

    # Case (ii): pins present, no fingerprint → trust as-is.
    if saved_fingerprint is None:
        return False, ""

    # Case (iii) + match: pins + fingerprint present → verify.
    recomputed = fingerprint_policy_gate_pins(snap_pins)
    if recomputed == saved_fingerprint:
        return False, ""

    # Mismatch — fail closed (§3.4).
    truncated_stored = saved_fingerprint[:12] if saved_fingerprint else ""
    truncated_recomputed = recomputed[:12] if recomputed else ""
    identity = ""
    if pipeline_id is not None:
        identity += f"pipeline {pipeline_id}, "
    identity += f"pipeline snapshot {snapshot_id}"
    if snapshot_version is not None:
        identity += f" (version {snapshot_version})"
    block_message = f"policy gate mechanism error: {POLICY_GATE_PIN_MISMATCH_MARKER} ({identity}, stored={truncated_stored}…, recomputed={truncated_recomputed}… — digest and content disagree; remediation: create a new run)"
    _log.error(
        "policy_gates.pin_fingerprint_mismatch",
        extra={
            "org_id": str(org_id),
            "run_id": str(run_id),
            "snapshot_id": str(snapshot_id),
            "pipeline_id": str(pipeline_id) if pipeline_id is not None else None,
            "snapshot_version": snapshot_version,
            "stored_fingerprint": saved_fingerprint,
            "recomputed_fingerprint": recomputed,
        },
    )
    return True, block_message


def _select_all_guardrail_definitions(
    guardrail_rows: list[Any],
    pinned_defs: list[Any],
    snap_pins: list[dict[str, Any]] | None,
    saved_fingerprint: str | None,
) -> list[Any]:
    """The guardrail defs bound for this run, BEFORE interception-point filtering.

    Shared by the ingestion pass (which then excludes output-point defs) and the
    FAR-2054 seam-coverage derivation (which counts them), so the two can never
    disagree about what is bound.
    """
    from farna.core.guardrails import to_engine_definition

    if _has_pinned_guardrail_set(snap_pins, saved_fingerprint):
        return list(pinned_defs)
    return [to_engine_definition(row) for row in guardrail_rows]


def _select_guardrail_definitions(
    guardrail_rows: list[Any],
    pinned_defs: list[Any],
    snap_pins: list[dict[str, Any]] | None,
    saved_fingerprint: str | None,
) -> list[Any]:
    """Item 10 invariant: pinned defs when the snapshot is pinned, else live rows.

    A snapshot with a NON-EMPTY pinned set evaluates exactly that set, even when
    EVERY pin fails to rebuild. Only a snapshot with NO pins (pre-migration /
    read failure) falls back to the live rows.

    FAR-209 Track B (D5): output-point guardrails are EXCLUDED from the input
    pass — they intercept at the executor's node-output seam instead. Unknown
    ``interception_point`` values are KEPT here (they still run this pass and
    its strict validation fails closed on them).
    """
    from farna.core.guardrails.output_intercept import exclude_non_input_interception_definitions

    return exclude_non_input_interception_definitions(_select_all_guardrail_definitions(guardrail_rows, pinned_defs, snap_pins, saved_fingerprint))


def _downgrade_guardrails_to_observe(guardrail_defs: list[Any]) -> list[Any]:
    """Item 9 — kill-switch: downgrade EVERY bound guardrail to observe."""
    from farna.core.guardrails import GuardrailAction

    downgraded = []
    for d in guardrail_defs:
        cfg = dict(d.config)
        cfg["action"] = GuardrailAction.OBSERVE.value
        downgraded.append(d.model_copy(update={"config": cfg}))
    return downgraded


async def _run_guardrail_interception_pass(
    request: _GuardrailPassRequest,
) -> tuple[dict[str, Any], list[Any], list[Any], bool, str, list[Any], str]:
    """Execute the interception pass and return every mutated run state field.

    Fail-closed for block/redact guardrails (any_guarding); observe/warn-only
    guardrails log-and-continue. Emits the interception latency metric. Returns
    ``(payload, results, redactions, blocked, block_message, skipped,
    blocking_check_name)`` in assignment order.

    The ingestion edge uses the direct ``config_json.action`` check — the
    Policy Gate resolver is NOT wired here (§1/§3.3: the ingestion edge is
    a pre-run safety gate, not a per-node policy evaluation).
    """
    from farna.core.check_engine import CheckEngine
    from farna.core.guardrails import _mechanism_fail_result, run_interception_pass_async

    start_wall = time.perf_counter()
    org_id = request.org_id
    guardrail_defs = request.guardrail_defs
    payload = request.payload
    skipped_guardrails = request.skipped_guardrails
    any_guarding = request.any_guarding
    is_detection_only = request.detection_only or bool(request.is_replay)
    try:
        outcome = await run_interception_pass_async(
            CheckEngine(),
            guardrail_defs,
            payload,
            detection_only=is_detection_only,
            skipped=skipped_guardrails,
        )
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.exception("guardrails.interception_error")
        if any_guarding:
            payload_out: dict[str, Any] = payload
            blocked = True
            block_message = "guardrail mechanism error at ingestion edge"
        else:
            payload_out = payload
            blocked = False
            block_message = ""
        # Keep muted guardrail mechanism evidence regardless of whether an
        # active sibling makes the outer interception path fail closed.
        results = [_mechanism_fail_result(d, "guardrail interception mechanism error") for d in guardrail_defs]
        redactions: list[Any] = []
        latency_ms = (time.perf_counter() - start_wall) * 1000
        _log.info(
            "guardrails.interception_latency_ms",
            extra={
                "org_id": str(org_id),
                "guardrail_count": len(guardrail_defs),
                "latency_ms": round(latency_ms, 3),
            },
        )
        return payload_out, results, redactions, blocked, block_message, skipped_guardrails, ""
    latency_ms = (time.perf_counter() - start_wall) * 1000
    _log.info(
        "guardrails.interception_latency_ms",
        extra={
            "org_id": str(org_id),
            "guardrail_count": len(guardrail_defs),
            "latency_ms": round(latency_ms, 3),
        },
    )
    return (
        outcome.payload,
        outcome.results,
        outcome.redactions,
        outcome.blocked,
        outcome.block_message,
        outcome.skipped,
        outcome.blocking_check_name,
    )


async def _enforce_guardrail_conformance(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    run_id: uuid.UUID,
    guardrail_defs: list[Any],
) -> tuple[bool, str]:
    """Conformance enforcement (FAR-223 item 7 "Plus").

    A block- or escalate-action guardrail carrying ``required_capabilities``
    that the org cannot satisfy blocks (fail closed — absent AND unknown) and
    fires a paging Notification via the alert path. Returns
    ``(blocked, block_message)``.
    """
    from farna.core.guardrails import non_conformant_blocking_guardrails, notify_guardrail_event

    conformance_registered = await _load_registered_guardrail_capabilities(session, org_id, guardrail_defs)
    for check_def, derivation in non_conformant_blocking_guardrails(guardrail_defs, conformance_registered):
        _log.warning(
            "guardrails.conformance_block",
            extra={
                "org_id": str(org_id),
                "guardrail": check_def.name,
                "state": derivation.state,
            },
        )
        block_message = f"guardrail {check_def.name!r} non-conformant: required capabilities unavailable ({', '.join(derivation.missing + derivation.unreadable) or 'unknown'})"
        await notify_guardrail_event(
            org_id,
            "guardrail_enforcement_gap",
            {
                "guardrail": check_def.name,
                "reason": "non_conformant",
                "state": derivation.state,
                "run_id": str(run_id),
            },
            run_id=run_id,
        )
        return True, block_message
    return False, ""


async def _audit_and_alert_skipped_guardrails(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    run_id: uuid.UUID,
    skipped_guardrails: list[Any],
) -> None:
    """Item 10/11 — audit + alert skipped pinned guardrails (best-effort)."""
    from farna.core.guardrails import (
        GUARDRAIL_SKIP_EXPECTED_REASONS,
        alert_unexpected_guardrail_skip,
        audit_guardrail_skip,
    )

    for skip in skipped_guardrails:
        await audit_guardrail_skip(session, org_id, run_id, skip)
        if skip.reason not in GUARDRAIL_SKIP_EXPECTED_REASONS:
            await alert_unexpected_guardrail_skip(org_id, run_id, skip)


def _derive_guardrail_summary(
    *,
    org_id: uuid.UUID,
    run_id: uuid.UUID,
    guardrail_defs: list[Any],
    guardrail_results: list[Any],
    guardrail_redactions: list[Any],
    skipped_guardrails: list[Any],
    guardrail_observed_by_check: dict[uuid.UUID, bool],
) -> dict[str, int] | None:
    """Item 11 — guardrail_summary telemetry snapshot + fired-signature log.

    TELEMETRY: best-effort fail-open — a summary-derivation failure must never
    break run creation; it degrades to no summary + a log.
    """
    from farna.core.guardrails import (
        build_guardrail_summary,
        log_guardrail_fired_signatures,
    )

    try:
        summary_json = build_guardrail_summary(
            bound=len(guardrail_defs) + len(skipped_guardrails),
            definitions=guardrail_defs,
            results=guardrail_results,
            redactions=guardrail_redactions,
            skipped=skipped_guardrails,
            observed_by_check=guardrail_observed_by_check,
        ).to_dict()
        log_guardrail_fired_signatures(
            org_id=org_id,
            run_id=run_id,
            definitions=guardrail_defs,
            results=guardrail_results,
        )
        return summary_json
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.exception("guardrails.summary_derive_failed", extra={"run_id": str(run_id)})
        return None


@dataclass
class _PinnedGuardrailState:
    """Replay pin-resolution output: pinned defs + skips + any pin-fingerprint block."""

    pinned_defs: list[Any]
    skipped_guardrails: list[Any]
    blocked: bool
    block_message: str
    snap_pins: list[dict[str, Any]] | None
    saved_fingerprint: str | None


@dataclass
class _GuardrailEnforcement:
    """State produced by the kill-switch / conformance / interception stages."""

    guardrail_defs: list[Any]
    payload: dict[str, Any]
    results: list[Any]
    redactions: list[Any]
    blocked: bool
    block_message: str
    blocking_check_name: str
    skipped_guardrails: list[Any]
    observed_by_check: dict[uuid.UUID, bool]


async def _resolve_pinned_guardrail_state(
    session: AsyncSession,
    request: _InterceptionRequest,
    guardrail_rows: list[Any],
) -> _PinnedGuardrailState:
    """Item 10 — resolve the replay's PINNED guardrail set (or the live-row fallback).

    A replay uses the pinned guardrail set from the snapshot, not the live
    rows. A pinned guardrail whose live row no longer exists (soft-deleted) is
    SKIPPED (never a run failure) with an audit event + enforcement-gap alert.
    A snapshot with no pins (pre-migration) falls back to the live rows.
    Non-replay runs carry an empty pinned state.
    """
    if not (request.is_replay and request.snapshot_id is not None):
        return _PinnedGuardrailState(
            pinned_defs=[],
            skipped_guardrails=[],
            blocked=False,
            block_message="",
            snap_pins=None,
            saved_fingerprint=None,
        )
    snap_pins, saved_fingerprint = await _load_snapshot_guardrail_pins(session, request.org_id, request.snapshot_id)
    pinned_defs, skipped_guardrails, blocked, block_message = await _rebuild_pinned_guardrail_defs(
        org_id=request.org_id,
        run_id=request.run_id,
        snapshot_id=request.snapshot_id,
        guardrail_rows=guardrail_rows,
        snap_pins=snap_pins,
        saved_fingerprint=saved_fingerprint,
    )
    return _PinnedGuardrailState(
        pinned_defs=pinned_defs,
        skipped_guardrails=skipped_guardrails,
        blocked=blocked,
        block_message=block_message,
        snap_pins=snap_pins,
        saved_fingerprint=saved_fingerprint,
    )


async def _enforce_guardrail_definitions(
    session: AsyncSession,
    request: _InterceptionRequest,
    guardrail_defs: list[Any],
    *,
    pinned: _PinnedGuardrailState,
) -> _GuardrailEnforcement:
    """Kill-switch, conformance and interception stages of the enforcement gate.

    Item 9 — kill-switch: downgrade EVERY bound guardrail to observe
    (shadow-only — compute + log, never block, never redact). Never a
    full disable: observe mode still computes and logs.

    Conformance enforcement (FAR-223 item 7 "Plus"): a block- or
    escalate-action guardrail carrying required_capabilities that the org
    cannot satisfy blocks (fail closed — absent AND unknown) and fires a
    paging Notification via the alert path. The derivation helper is
    shipped; this is its dispatch-time wiring. Only applied when a
    conformance block actually fires — a clean conformance result must
    never clear a block already set by the pin-fingerprint check.
    """
    from farna.core.guardrails import GuardrailAction

    org_id = request.org_id
    run_id = request.run_id
    payload = request.payload
    skipped_guardrails = pinned.skipped_guardrails

    if request.guardrails_kill_switch:
        guardrail_defs = _downgrade_guardrails_to_observe(guardrail_defs)
        _log.warning("guardrails.kill_switch_active", extra={"org_id": str(org_id)})

    observed_by_check = {d.id: d.config.get("action") == GuardrailAction.OBSERVE for d in guardrail_defs}
    conformance_blocked, conformance_message = await _enforce_guardrail_conformance(
        session,
        org_id=org_id,
        run_id=run_id,
        guardrail_defs=guardrail_defs,
    )
    blocked = pinned.blocked or conformance_blocked
    block_message = conformance_message if conformance_blocked else pinned.block_message

    results: list[Any] = []
    redactions: list[Any] = []
    blocking_check_name = ""
    if not blocked:
        (
            payload,
            results,
            redactions,
            blocked,
            block_message,
            skipped_guardrails,
            blocking_check_name,
        ) = await _run_guardrail_interception_pass(
            _GuardrailPassRequest(
                org_id=org_id,
                guardrail_defs=guardrail_defs,
                payload=payload,
                is_replay=request.is_replay,
                skipped_guardrails=skipped_guardrails,
                any_guarding=any(not d.is_muted and d.config.get("action") in (GuardrailAction.BLOCK, GuardrailAction.REDACT, GuardrailAction.ESCALATE) for d in guardrail_defs),
                detection_only=False,
            )
        )
    elif conformance_blocked:
        # A conformance block is decided before enforcement. Still run every
        # definition in detection-only mode so muted siblings retain their
        # evidence, without allowing detection to clear or weaken the block.
        _, results, redactions, _, _, skipped_guardrails, _ = await _run_guardrail_interception_pass(
            _GuardrailPassRequest(
                org_id=org_id,
                guardrail_defs=guardrail_defs,
                payload=payload,
                is_replay=request.is_replay,
                skipped_guardrails=skipped_guardrails,
                any_guarding=False,
                detection_only=True,
            )
        )
    # NOTE (item 10 invariant): a conformance block (``blocked`` True via
    # the block above) must NOT clear the accumulated pin-skips collected
    # earlier in this seam — they survive the conformance path and are
    # still audited + alerted just below. The pass only ever replaces
    # ``skipped_guardrails`` with its own carried skips (via
    # ``outcome.skipped``), so there is no stale-skip case to clear.

    return _GuardrailEnforcement(
        guardrail_defs=guardrail_defs,
        payload=payload,
        results=results,
        redactions=redactions,
        blocked=blocked,
        block_message=block_message,
        blocking_check_name=blocking_check_name,
        skipped_guardrails=skipped_guardrails,
        observed_by_check=observed_by_check,
    )


async def _run_guardrail_gate(
    session: AsyncSession,
    request: _InterceptionRequest,
    *,
    guardrail_rows: list[Any],
    pinned: _PinnedGuardrailState,
) -> _GuardrailInterception:
    """Run the enforcement gate over the selected guardrail definitions.

    Stage order (FAR-208): definition selection → cap enforcement (fail
    closed) → kill-switch downgrade → conformance enforcement → the
    interception pass (only when not already blocked — a pin-fingerprint or
    conformance block must never be cleared) → skip audit/alert → summary
    telemetry. See :func:`_intercept_guardrails` for the documented invariants
    each stage preserves.
    """
    from farna.core.guardrails import guardrail_cap_violation

    org_id = request.org_id
    run_id = request.run_id

    guardrail_defs = _select_guardrail_definitions(guardrail_rows, pinned.pinned_defs, pinned.snap_pins, pinned.saved_fingerprint)

    # Item 7 — cap enforcement (fail closed): a single node binding more
    # than the per-node guardrail cap is a mechanism error. Graph-save
    # rejects the authoring-time case; this is the defensive backstop.
    cap_violation = guardrail_cap_violation(guardrail_defs)
    if cap_violation:
        # nosemgrep: python-duplicate-string-literal -- pre-existing duplicate literal; baseline span shifted by this change
        _log.warning("guardrails.cap_violation", extra={"org_id": str(org_id), "detail": cap_violation})
        enforcement = _GuardrailEnforcement(
            guardrail_defs=guardrail_defs,
            payload=request.payload,
            results=[],
            redactions=[],
            blocked=True,
            block_message=f"guardrail mechanism error: {cap_violation}",
            blocking_check_name="",
            skipped_guardrails=pinned.skipped_guardrails,
            observed_by_check={},
        )
    else:
        enforcement = await _enforce_guardrail_definitions(session, request, guardrail_defs, pinned=pinned)

    # Item 10 — audit + alert skipped pinned guardrails (best-effort: the
    # skip is the policy; a failed audit/alert never breaks the run).
    # Item 11 — a skip NOT explained by soft-deleted pin state is
    # UNEXPECTED and pages an additional ``guardrail_unexpected_skip``
    # alert (Notification Log + Error Forwarders).
    await _audit_and_alert_skipped_guardrails(
        session,
        org_id=org_id,
        run_id=run_id,
        skipped_guardrails=enforcement.skipped_guardrails,
    )

    # Item 11 — guardrail_summary telemetry snapshot + per-pattern
    # fired-signature regression log. Computed BEFORE the run row exists so
    # it can be persisted on the Run in one place. ``bound`` = the guardrail
    # rows bound at run start (pinned set or live fallback) INCLUDING
    # skipped pins, so ``evaluated + errored + skipped == bound`` holds by
    # construction (build_guardrail_summary absorbs no-clean-detection
    # guardrails into ``errored``). TELEMETRY: best-effort fail-open — a
    # summary-derivation failure must never break run creation (the
    # enforcement already happened); it degrades to no summary + a log.
    summary_json = _derive_guardrail_summary(
        org_id=org_id,
        run_id=run_id,
        guardrail_defs=enforcement.guardrail_defs,
        guardrail_results=enforcement.results,
        guardrail_redactions=enforcement.redactions,
        skipped_guardrails=enforcement.skipped_guardrails,
        guardrail_observed_by_check=enforcement.observed_by_check,
    )

    return _GuardrailInterception(
        payload=enforcement.payload,
        results=enforcement.results,
        redactions=enforcement.redactions,
        blocked=enforcement.blocked,
        block_message=enforcement.block_message,
        blocking_check_name=enforcement.blocking_check_name,
        observed_by_check=enforcement.observed_by_check,
        summary_json=summary_json,
    )


async def _verify_snapshot_policy_gate(
    session: AsyncSession,
    request: _InterceptionRequest,
) -> tuple[bool, str]:
    """Verify the run's policy-gate pin fingerprint at run start (FAR-967 chunk 10).

    Spec §3.4 / criteria 4 + 16: verified at RUN START — whenever the run
    carries a snapshot_id, not only on replay.  A fresh snapshot's
    fingerprint matches trivially (the pins + digest are written
    atomically at creation), so this is a cheap integrity read for every
    run; a genuine mismatch blocks the run before ANY evaluation happens
    (the run is stamped terminal check_failed below and never dispatched).

    The operator control (§5, disabled-gate exclusion) is deliberately NOT
    re-implemented here: enforcement lives exclusively in the executor's
    per-gate check-def build (``check_defs.gate_disabled_excluded``), which
    is the authoritative record (FAR-967 F8 — no duplicate filter copy).

    Returns ``(blocked, block_message)``; ``(False, "")`` for a run with no
    snapshot to verify.
    """
    if request.snapshot_id is None:
        return False, ""
    (
        pg_snap_pins,
        pg_saved_fp,
        pg_snapshot_version,
    ) = await _load_snapshot_policy_gate_pins(session, request.org_id, request.snapshot_id)
    return _verify_policy_gate_pin_fingerprint(
        org_id=request.org_id,
        run_id=request.run_id,
        snapshot_id=request.snapshot_id,
        snap_pins=pg_snap_pins,
        saved_fingerprint=pg_saved_fp,
        pipeline_id=request.pipeline_id,
        snapshot_version=pg_snapshot_version,
    )


async def _intercept_guardrails(
    session: AsyncSession,
    request: _InterceptionRequest,
) -> _GuardrailInterception:
    """Guardrail interception (FAR-208 item 2) — the ingestion edge.

    The two-phase pass runs BEFORE the run's input_payload is persisted, so
    persisted state is post-redaction. A block outcome creates the run as a
    TERMINAL check_failed run instead of a pending/executable one. Replays
    (``is_replay=True``) are detection-only — no act, no re-block (item 10).

    Mechanism errors FAIL CLOSED when any bound guardrail carries a block or
    redact action (item 7: warn-on-error applies to warn-action only);
    observe/warn-only guardrails log-and-continue on mechanism error.

    FAR-967 chunk 10: also verifies the policy-gate pin fingerprint
    (§3.4) and applies the operator control (§5) to filter disabled gates.
    """
    from farna.db.crud.guardrail_config import load_pipeline_guardrail_rows

    guardrail_rows = await load_pipeline_guardrail_rows(
        session,
        pipeline_id=request.pipeline_id,
        organisation_id=request.org_id,
    )
    pinned = await _resolve_pinned_guardrail_state(session, request, guardrail_rows)

    # FAR-2054: the node-output seam's coverage input — output-point guardrails
    # bound to this run. Derived from the SAME bound set the ingestion pass
    # selects from (before its output-point exclusion), so the two never drift.
    from farna.core.guardrails.output_intercept import filter_output_interception_definitions

    output_guardrail_count = len(
        filter_output_interception_definitions(
            _select_all_guardrail_definitions(
                guardrail_rows,
                pinned.pinned_defs,
                pinned.snap_pins,
                pinned.saved_fingerprint,
            )
        )
    )

    # ── FAR-967 chunk 10: policy-gate pin fingerprint verification ────────
    policy_gate_blocked, policy_gate_block_message = await _verify_snapshot_policy_gate(session, request)

    # If the policy-gate fingerprint mismatched, block immediately — do not
    # proceed to the guardrail interception pass.
    if policy_gate_blocked:
        return _GuardrailInterception(
            payload=request.payload,
            results=[],
            redactions=[],
            blocked=True,
            block_message=policy_gate_block_message,
            blocking_check_name="",
            observed_by_check={},
            summary_json=None,
            output_guardrail_count=output_guardrail_count,
        )

    if _has_guardrail_work(guardrail_rows, pinned.pinned_defs, pinned.skipped_guardrails, pinned.blocked):
        interception = await _run_guardrail_gate(session, request, guardrail_rows=guardrail_rows, pinned=pinned)
        interception.output_guardrail_count = output_guardrail_count
        return interception
    return _GuardrailInterception(
        payload=request.payload,
        results=[],
        redactions=[],
        blocked=pinned.blocked,
        block_message=pinned.block_message,
        blocking_check_name="",
        observed_by_check={},
        summary_json=None,
        output_guardrail_count=output_guardrail_count,
    )


def _inject_engine_payload_keys(
    stored_payload: dict[str, Any],
    feedback_correction: dict[str, Any] | None,
    coalesce_key: str | None,
    ci_failure_coalesce_key: str | None = None,
) -> dict[str, Any]:
    """Stamp engine-only payload keys AFTER the reserved-key strip (never forgeable).

    ``_feedback_correction`` (FAR-142): the key is reserved and stripped, so a
    user payload can never forge correction-run context. Correction runs flow
    the value through the explicit ``feedback_correction`` kwarg instead — the
    value still reaches the stored input_payload (and executor._seed_state's
    promotion to run_context), but only engine callers can set it.

    ``coalesce_key`` (FAR-604): the stable coalesce key is stamped AFTER the
    strip (system-managed, never forgeable) so the pending run is findable by
    coalesce_pending_run. Included in input_hash like the rest of the stored
    payload.

    ``ci_failure_coalesce_key`` (FAR-1034): the PR + head-SHA identity of a
    CI-failure delivery, stamped AFTER the strip so it survives a trigger's
    ``payload_mapping`` (which replaces the payload wholesale). The in-flight
    suppression leg reads it back via ``read_ci_failure_coalesce_key``; without
    it the leg would silently re-derive from the mapped payload and never match.
    """
    if feedback_correction is not None:
        stored_payload["_feedback_correction"] = feedback_correction
    if coalesce_key is not None:
        stored_payload[_COALESCE_KEY_FIELD] = coalesce_key
    if ci_failure_coalesce_key is not None:
        stored_payload[_CI_FAILURE_COALESCE_KEY_FIELD] = ci_failure_coalesce_key
    return stored_payload


def _stamp_guardrail_blocked_run(run: Run, guardrail_block_message: str) -> None:
    """Stamp a guardrail-blocked run TERMINAL (check_failed) at the ingestion edge.

    The run is created only so the failure is visible in the run list. It is
    NEVER dispatched to the executor (dispatch_run refuses terminal runs),
    never retried, and has no HITL gate to resume.
    """
    run.status = "check_failed"
    run.error_code = "check.blocked"
    run.error_detail = scrub_text_credentials(guardrail_block_message)
    run.completed_at = datetime.now(UTC)


async def _resolve_owner_team_id(
    session: AsyncSession,
    owner_team_id: uuid.UUID | None,
    pipeline_id: uuid.UUID,
) -> uuid.UUID | None:
    """Team-boundary stamping: inherit the pipeline's owner team when none passed.

    ``Run.owner_team_id`` is the source of truth for the MCP team-boundary
    guards and the analytics facts (``RunDailyFact.team_id``); without this
    stamp, every guard reads a NULL owner and silently treats cross-team runs
    as org-level.
    """
    if owner_team_id is not None:
        return owner_team_id
    return (await session.execute(select(Pipeline.owner_team_id).where(Pipeline.id == pipeline_id))).scalar_one_or_none()


async def _read_work_item_refs_required(session: AsyncSession, pipeline_id: uuid.UUID) -> bool:
    """Read the pipeline's ``work_item_refs_required`` flag (FAR-794 slice 2a).

    The flag lives in ``Pipeline.run_context_defaults`` (the existing JSON
    defaults column — no schema change) as ``work_item_refs_required: true``.
    Fail-open on any unreadable/missing shape: the flag is an intake
    validation convenience, not a security control, so a malformed defaults
    blob degrades to "not required" rather than blocking run creation.
    """
    defaults = (await session.execute(select(Pipeline.run_context_defaults).where(Pipeline.id == pipeline_id))).scalar_one_or_none()
    if not isinstance(defaults, dict):
        return False
    return defaults.get("work_item_refs_required") is True


async def _persist_guardrail_check_results(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    run_id: uuid.UUID,
    guardrail_results: list[Any],
    guardrail_observed_by_check: dict[uuid.UUID, bool],
    owner_team_id: uuid.UUID | None = None,
) -> None:
    """Persist guardrail check results (evidence deltas vs the pre-act base).

    detail is count-only / pattern-descriptive — never raw payload (item 7
    no-raw-persist). Observe-mode guardrails stamp observed=True so the
    guardrail_summary observed bucket is counted exactly once.

    Also appends one generic Evidence fact per decision (FAR-1293 — the
    evidence store's first production producer), routed through
    ``append_evidence`` so the key-namespace ownership check runs before any
    row is added.
    """
    from farna.db.models.check import Check as _CheckModel
    from farna.db.models.check_result import CheckResult as CheckResultModel

    # FAR-382: stamp the definition version snapshot so a later rubric bump
    # never makes this guardrail outcome look like a regression. The engine
    # DTO carries no version, so resolve it from the (org-scoped) definition
    # rows in one batched query rather than N+1.
    # FAR-1729: the version lives on ``checks`` (the storage source since the
    # 0254 cutover) — the frozen ``check_definitions`` snapshot has no row for
    # a post-cutover guardrail, so every such result was stamped NULL.
    guardrail_check_ids = {gr.check_id for gr in guardrail_results}
    version_by_check_id: dict[uuid.UUID, int] = {}
    if guardrail_check_ids:
        def_rows = (
            await session.execute(
                select(_CheckModel.id, _CheckModel.version).where(
                    _CheckModel.id.in_(guardrail_check_ids),
                    _CheckModel.organisation_id == org_id,
                )
            )
        ).all()
        version_by_check_id = {row.id: row.version for row in def_rows}

    for gr in guardrail_results:
        session.add(
            CheckResultModel(
                organisation_id=org_id,
                run_id=run_id,
                node_id=None,
                check_id=gr.check_id,
                check_definition_version=version_by_check_id.get(gr.check_id),
                # ``outcome`` is NOT NULL with no server default by design: a
                # write that forgets it must fail. A guardrail is deterministic,
                # so its outcome is the same projection the 0330 backfill used.
                outcome="pass" if gr.passed else "fail",
                passed=gr.passed,
                score=gr.score,
                detail=(scrub_text_credentials(gr.detail or "") or "")[:2000],
                observed=guardrail_observed_by_check.get(gr.check_id, False),
            )
        )

    # FAR-1293 — the append-only evidence store's FIRST production write: one
    # fact per guardrail/check decision. Key ``check_guardrail_<check_id>`` sits
    # inside the ``check`` producer's owned ``check_`` namespace, and the write
    # routes through ``append_evidence`` -> ``assert_write_authorisation``, so
    # an unowned namespace is refused (EvidenceWriteAuthorisationError
    # propagates out of create_run and aborts the run's transaction — the
    # refusal fails CLOSED, never a silently-dropped or unauthorised fact).
    # Subject is the run, so ``fetch("run", str(run_id), org)`` returns every
    # guardrail decision recorded for that run. Deferred import (like every
    # other core import in this module); the narrow
    # ``db.crud.run -> core.check_engine.evidence_layer`` edge carries its own
    # ``db-does-not-import-core`` exemption entry — same cross-boundary
    # category as the existing FAR-208 ``db.crud.run -> core.check_engine``
    # guardrail seam this write hangs off.
    from farna.core.check_engine.evidence_layer import append_evidence

    for gr in guardrail_results:
        append_evidence(
            session,
            organisation_id=org_id,
            key=f"check_guardrail_{gr.check_id}",
            subject_type="run",
            subject_id=str(run_id),
            value=gr.passed,
            producer_type="check",
            producer_id=gr.check_id,
            # ADR 070 Phase 1A: the fact belongs to the run's team. ``create_run``
            # has already resolved and stamped ``Run.owner_team_id`` (or left it
            # NULL for an org-level pipeline), so this can never differ from the
            # run it describes.
            owner_team_id=owner_team_id,
        )


async def _compensate_blocked_run_best_effort(
    session: AsyncSession,
    run: Run,
    *,
    run_id: uuid.UUID,
    guardrail_block_message: str,
    guardrail_blocking_check_name: str,
) -> None:
    """Run-termination compensation (FAR-213) — best-effort + failure-isolated.

    Runs AFTER the terminal status write (the run was flushed above): writes
    the blocked_partial summary and, when a connector hub is supplied,
    compensates executed nodes' external side effects. It must NEVER block or
    delay the terminal write and never propagate — guard-the-guard: any
    compensation raise is logged + audited here. At the ingestion edge no
    nodes have executed (connector_hub is always None here), so only the
    summary + summary audit are written; the mid-run terminalization paths
    call compensate_blocked_run directly with the executed node outputs and a
    connector hub.
    """
    from farna.core.guardrails.compensation import compensate_blocked_run

    try:
        await compensate_blocked_run(
            session,
            run,
            guardrail_block=guardrail_block_message,
            blocking_check_name=guardrail_blocking_check_name,
        )
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.exception("guardrails.compensation.error run=%s", run_id)


def graph_contains_dispatch(graph_json: Any) -> bool:
    """Whether a snapshot graph routes at least one node to the dispatch verb (FAR-1141).

    The predicate behind ``runs.execution_origin = 'dispatched'``: a True here
    means part of this run's work is executed OUTSIDE Modulo, so every
    claim-ready read surface must be able to tell it apart from a run Modulo
    executed itself (ADR-042).

    FAR-1141 (CRITICAL 2): keyed on the SAME condition the engine routes on —
    ``graph_validator.connector_binding_operation`` (the binding's
    ``operation``, with the engine's own ``node_type`` fallback) — never on
    ``node_type`` alone. Keying on the type both over-claimed (a ``dispatch``
    node left at the API's ``operation="query"`` default ran a query yet
    stamped ``dispatched``) and under-claimed (a ``connector`` / ``router`` /
    ``hitl`` node carrying ``operation="dispatch"`` fired a real external job
    yet stamped NULL, rendering as Modulo-executed).

    Pure and unit-testable. Fail-safe: ``None``, a non-dict, or a missing /
    non-list ``nodes`` returns ``False`` — an unreadable graph is never
    claimed as dispatched. Only the top-level ``nodes`` list is scanned,
    exactly like :func:`_graph_contains_sandbox_agent`: snapshots are expanded
    at creation (``create_snapshot_from_live_graph``), so a dispatch node of a
    composite template appears directly in the snapshot's top-level ``nodes``.
    """
    if not isinstance(graph_json, dict):
        return False
    nodes = graph_json.get("nodes")
    if not isinstance(nodes, list):
        return False
    return any(isinstance(node, dict) and connector_binding_operation(node) == "dispatch" for node in nodes)


async def _validate_resume_thread_override(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    parent_run_id: uuid.UUID,
    thread_id: str | None,
) -> None:
    """Validate a resume child's thread override against its parent (FAR-153 / §15.1).

    §15.1 — the thread override must be the PARENT's thread, not just any
    non-empty string. Both partial unique indexes EXCLUDE resume rows (that is
    the whole point of dropping the global thread unique), so without this read
    a wrong-thread resume — even a thread owned by a run in ANOTHER org — would
    pass validation and every DB fence silently, landing a child on someone
    else's checkpoint (or a foreign-org thread). One org-scoped read of the
    parent, before any write; the parent must exist in THIS org (a resume never
    crosses orgs).
    """
    if not thread_id:
        # A resume that does not carry its parent's thread gets a fresh one and
        # continues NOTHING — the silent failure mode the override kwarg exists
        # to prevent.
        raise ValueError("run_group_kind='resume' requires thread_id=<parent's thread> — a resume child must continue its parent's checkpoint (§15.1)")
    parent = (
        await session.execute(
            select(Run.id, Run.langgraph_thread_id).where(
                Run.id == parent_run_id,
                Run.organisation_id == org_id,
            )
        )
    ).one_or_none()
    if parent is None:
        raise ValueError("run_group_kind='resume' parent_run_id not found in this org — the resume child's parent must be a run of the same organisation (§15.1)")
    if thread_id != parent.langgraph_thread_id:
        raise ValueError(f"run_group_kind='resume' thread_id must equal the parent run's langgraph_thread_id — got {thread_id!r}, parent is on {parent.langgraph_thread_id!r} (§15.1)")


async def _validate_run_grouping_kwargs(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    parent_run_id: uuid.UUID | None,
    run_group_id: uuid.UUID | None,
    run_group_kind: str | None,
    thread_id: str | None,
) -> None:
    """Validate ``create_run``'s grouping kwargs at the persist boundary (FAR-153 / §15.1).

    The ``run_idempotency_key`` fail-loud pattern: these are caller-contract
    violations, so a typo or a missing field must raise here rather than
    silently write a row the group queries and the two partial unique indexes
    cannot govern. The resume thread check needs ONE read (the parent row) —
    still before any write. Extracted from ``create_run`` to keep that
    function's cognitive complexity within the Sonar S3776 threshold.
    """
    if run_group_kind is not None:
        if run_group_kind not in RUN_GROUP_KIND_VALUES:
            raise ValueError(f"invalid run_group_kind: {run_group_kind!r} (expected one of {sorted(RUN_GROUP_KIND_VALUES)!r})")
        if parent_run_id is None:
            # Both kinds are CHILD rows per §15.1. Without a parent the
            # exactly-one-resume partial unique (parent_run_id WHERE
            # kind='resume') never indexes the row — NULL parents are distinct
            # in a unique index — so a parentless resume would silently bypass
            # the double-resume fence.
            raise ValueError("run_group_kind requires parent_run_id — retry/resume rows are child rows (§15.1)")
        if run_group_id is None:
            raise ValueError(f"run_group_kind={run_group_kind!r} requires run_group_id (the group's root run id, §15.1)")
        if run_group_kind == RUN_GROUP_KIND_RESUME:
            await _validate_resume_thread_override(
                session,
                org_id=org_id,
                parent_run_id=parent_run_id,
                thread_id=thread_id,
            )
    if thread_id is not None and not thread_id:
        raise ValueError("thread_id override must be a non-empty string")


def _reject_unknown_options(options: Mapping[str, Any], allowed: Iterable[str], func_name: str) -> None:
    """Fail loudly on an option the option group does not declare.

    mypy validates keyword names for a literal call, but a caller splatting a
    ``dict[str, Any]`` bypasses the static check, so the runtime guard remains
    the backstop. Shared by the grouped CRUD entry points in this module.
    """
    unknown_options = set(options) - set(allowed)
    if unknown_options:
        raise TypeError(f"unexpected {func_name} options: {sorted(unknown_options)}")


def _guardrail_suppression_reason(*, is_replay: bool | None, kill_switch: bool) -> str | None:
    """Return why guardrail enforcement was suppressed on this run, if it was.

    Extracted from :func:`create_run` so the two suppression modes (a
    detection-only replay, an org observe-only kill-switch) stay readable
    without adding branches to the run-creation body (python:S3776).
    """
    if is_replay:
        return "replay run; guardrails are detection-only"
    if kill_switch:
        return "org guardrails kill-switch is on; guardrails are observe-only"
    return None


class CreateRunOptions(TypedDict, total=False):
    """Keyword-only options accepted by :func:`create_run` (python:S107).

    Grouped behind ``**options: Unpack[CreateRunOptions]`` so the function
    stays inside the S107 parameter budget without changing a single caller:
    every option keeps its exact name, type and ``None`` default, and mypy
    still type-checks each keyword at the call site.
    """

    account_id: uuid.UUID | None
    trigger_id: uuid.UUID | None
    owner_team_id: uuid.UUID | None
    parent_run_id: uuid.UUID | None
    rate_limit_key: str | None
    work_item_id: uuid.UUID | None
    work_item_refs: list[dict[str, Any]] | None
    is_replay: bool | None
    variant_group_id: uuid.UUID | None
    batch_id: uuid.UUID | None
    variant_config_snapshot: dict[str, Any] | None
    feedback_correction: dict[str, Any] | None
    coalesce_key: str | None
    ci_failure_coalesce_key: str | None
    run_group_id: uuid.UUID | None
    run_group_kind: str | None
    thread_id: str | None
    connector_binding_resolver: Callable[[tuple[dict[str, Any], ...]], tuple[Any | None, Any | None]] | None
    alert_provider: str | None


@dataclass(frozen=True)
class _CreateRunIdentity:
    """Identity state resolved at run creation (thread, number, anchor, refs)."""

    thread_id: str
    run_number: int
    idempotency_key: str
    work_item_id: uuid.UUID | None
    work_item_refs: list[dict[str, Any]] | None
    owner_team_id: uuid.UUID | None


@dataclass(frozen=True)
class _CreateRunOptionsView:
    """The declared :class:`CreateRunOptions` values, read once per create."""

    account_id: uuid.UUID | None
    trigger_id: uuid.UUID | None
    owner_team_id: uuid.UUID | None
    parent_run_id: uuid.UUID | None
    rate_limit_key: str | None
    work_item_id: uuid.UUID | None
    work_item_refs: list[dict[str, Any]] | None
    is_replay: bool | None
    variant_group_id: uuid.UUID | None
    batch_id: uuid.UUID | None
    variant_config_snapshot: dict[str, Any] | None
    feedback_correction: dict[str, Any] | None
    coalesce_key: str | None
    ci_failure_coalesce_key: str | None
    run_group_id: uuid.UUID | None
    run_group_kind: str | None
    thread_id: str | None
    connector_binding_resolver: Callable[[tuple[dict[str, Any], ...]], tuple[Any | None, Any | None]] | None
    alert_provider: str | None


def _read_create_run_options(options: CreateRunOptions) -> _CreateRunOptionsView:
    """Read every declared option into one immutable view.

    ``total=False`` models the defaults, so an unset option resolves to ``None``
    here exactly as the per-name ``options.get(name)`` reads did.
    """
    return _CreateRunOptionsView(
        account_id=options.get("account_id"),
        trigger_id=options.get("trigger_id"),
        owner_team_id=options.get("owner_team_id"),
        parent_run_id=options.get("parent_run_id"),
        rate_limit_key=options.get("rate_limit_key"),
        work_item_id=options.get("work_item_id"),
        work_item_refs=options.get("work_item_refs"),
        is_replay=options.get("is_replay"),
        variant_group_id=options.get("variant_group_id"),
        batch_id=options.get("batch_id"),
        variant_config_snapshot=options.get("variant_config_snapshot"),
        feedback_correction=options.get("feedback_correction"),
        coalesce_key=options.get("coalesce_key"),
        ci_failure_coalesce_key=options.get("ci_failure_coalesce_key"),
        run_group_id=options.get("run_group_id"),
        run_group_kind=options.get("run_group_kind"),
        thread_id=options.get("thread_id"),
        connector_binding_resolver=options.get("connector_binding_resolver"),
        alert_provider=options.get("alert_provider"),
    )


def _validate_run_alert_provider(trigger_type: str, alert_provider: str | None) -> str | None:
    if trigger_type == OBSERVABILITY_ALERT_TRIGGER_TYPE:
        if alert_provider not in OBSERVABILITY_ALERT_PROVIDERS:
            raise ValueError("observability_alert runs require an alert_provider in ('sentry', 'datadog')")
        return alert_provider
    if alert_provider is not None:
        raise ValueError("alert_provider is only valid for observability_alert runs")
    return None


async def create_run(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    pipeline_id: uuid.UUID,
    snapshot_id: uuid.UUID,
    trigger_type: str,
    input_payload: dict[str, Any],
    **options: Unpack[CreateRunOptions],
) -> Run:
    """Create a run; optional run metadata rides on :class:`CreateRunOptions`."""
    _reject_unknown_options(options, CreateRunOptions.__annotations__, "create_run")
    opts = _read_create_run_options(options)
    _validate_run_alert_provider(trigger_type, opts.alert_provider)
    # FAR-153 / §15.1 — validate the grouping kwargs at the persist boundary
    # BEFORE any DB write (the ``run_idempotency_key`` fail-loud pattern).
    await _validate_run_grouping_kwargs(
        session,
        org_id=org_id,
        parent_run_id=opts.parent_run_id,
        run_group_id=opts.run_group_id,
        run_group_kind=opts.run_group_kind,
        thread_id=opts.thread_id,
    )

    try:
        guardrails_kill_switch, admission_deferred = await _enforce_run_creation_gates(
            session,
            org_id=org_id,
            pipeline_id=pipeline_id,
            snapshot_id=snapshot_id,
            trigger_id=opts.trigger_id,
            trigger_type=trigger_type,
        )
    except BindingRefusedError as exc:
        from farna.composition_root.binding_validation import defer_capability_binding_refusal_audit

        defer_capability_binding_refusal_audit(
            session,
            org_id=org_id,
            pipeline_id=pipeline_id,
            snapshot_id=snapshot_id,
            trigger_type=trigger_type,
            error=exc,
        )
        raise

    # Reserved-key strip (FAR-142 security control, ALWAYS-ON): reserved keys
    # are system-managed and must never be forgeable via input_payload. The
    # strip happens BEFORE _input_hash() so an injected reserved key cannot
    # alter the run's hash, and the STRIPPED payload is what gets stored.
    stored_payload = _strip_reserved_keys(input_payload)

    run_id = uuid.uuid4()
    interception, seam_coverage = await _run_ingestion_guardrails(
        session,
        org_id=org_id,
        pipeline_id=pipeline_id,
        run_id=run_id,
        payload=stored_payload,
        is_replay=opts.is_replay,
        snapshot_id=snapshot_id,
        guardrails_kill_switch=guardrails_kill_switch,
    )
    stored_payload = _inject_engine_payload_keys(
        interception.payload,
        opts.feedback_correction,
        opts.coalesce_key,
        opts.ci_failure_coalesce_key,
    )
    stored_payload = _scrub_run_input_payload(stored_payload)

    identity = await _resolve_run_creation_identity(
        session,
        stored_payload=stored_payload,
        org_id=org_id,
        pipeline_id=pipeline_id,
        run_id=run_id,
        trigger_type=trigger_type,
        parent_run_id=opts.parent_run_id,
        work_item_id=opts.work_item_id,
        work_item_refs=opts.work_item_refs,
        thread_id=opts.thread_id,
        owner_team_id=opts.owner_team_id,
    )
    await reserve_run_budget(
        session,
        org_id=org_id,
        team_id=identity.owner_team_id,
        run_id=run_id,
    )
    # FAR-1141 / ADR-042: the run executes its FROZEN snapshot, so the origin
    # classification reads THAT snapshot's graph.
    execution_origin, capture_payload, graph_json, environment_profile_id, model_backend_pins_json, pipeline_config = await _read_snapshot_capture_source(
        session,
        snapshot_id=snapshot_id,
        pipeline_id=pipeline_id,
        trigger_type=trigger_type,
    )
    queue_priority = await _resolve_run_queue_priority(
        session,
        org_id=org_id,
        pipeline_id=pipeline_id,
        parent_run_id=opts.parent_run_id,
        run_id=run_id,
    )

    run = _build_created_run(
        run_id=run_id,
        org_id=org_id,
        pipeline_id=pipeline_id,
        snapshot_id=snapshot_id,
        trigger_type=trigger_type,
        execution_origin=execution_origin,
        queue_priority=queue_priority,
        stored_payload=stored_payload,
        identity=identity,
        options=opts,
        interception=interception,
        seam_coverage=seam_coverage,
        admission_deferred=admission_deferred,
    )
    await _insert_created_run(session, run, pipeline_id=pipeline_id, rate_limit_key=opts.rate_limit_key)
    # FLOOR-01: every run mint converges here, so the control-plane policy
    # decision point records the run's dispatch decision in the same
    # transaction. The runner dispatch path enforces that decision against the
    # read-only baked bundle before a job starts.
    from farna.core.policy_decision.control_plane import record_run_dispatch_policy_decision

    await record_run_dispatch_policy_decision(session, organisation_id=org_id, run_id=run_id)
    capture_record(
        session,
        run_id=run_id,
        record_class="configuration_snapshot",
        payload=capture_payload,
    )
    try:
        await mint_run_binding_snapshot_in_session(
            session,
            run_id=run_id,
            org_id=org_id,
            pipeline_id=pipeline_id,
            graph_json=graph_json,
            model_backend_pins_json=model_backend_pins_json,
            environment_profile_id=environment_profile_id,
            variant_config_snapshot=opts.variant_config_snapshot,
            snapshot_reference=RunSnapshotReference(
                snapshot_id=snapshot_id,
                snapshot_version=await _snapshot_version(session, snapshot_id),
            ),
            onboarding_source=session.info.get("_onboarding_source") if trigger_type == _MANUAL_TRIGGER_TYPE else None,
            connector_binding_resolver=opts.connector_binding_resolver,
            endpoint_profile=endpoint_profile_from_pipeline_config(pipeline_config),
        )
    except BindingRefusedError as exc:
        from farna.composition_root.binding_validation import defer_capability_binding_refusal_audit

        defer_capability_binding_refusal_audit(
            session,
            org_id=org_id,
            pipeline_id=pipeline_id,
            snapshot_id=snapshot_id,
            trigger_type=trigger_type,
            error=exc,
        )
        raise
    await _finalise_created_run(
        session,
        run,
        org_id=org_id,
        run_id=run_id,
        interception=interception,
        canonical_refs=identity.work_item_refs,
    )
    if run.status in TERMINAL_STATUSES:
        await _release_reservation_for_terminal_run(session, run)
    return run


async def _enforce_run_creation_gates(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    pipeline_id: uuid.UUID,
    snapshot_id: uuid.UUID,
    trigger_id: uuid.UUID | None,
    trigger_type: str,
) -> tuple[bool, bool]:
    """Run every pre-insert admission gate; returns (kill_switch, admission_deferred).

    Soft-deleted-org guard — a run must never be created in an org whose
    deletion flow has set status='deleted' (or in a hard-deleted org).

    DB capacity hard-stop (FAR-426): refuse a NEW run when a *fixed* DB is
    at/over the 98% threshold. This is the boundary where a run is created —
    a resume, retention sweep or admin operation never reaches it. Fail-open:
    a broken capacity probe can never block run creation (it allows the run).
    Raises ``StorageExhaustedError`` (modulo.db.capacity); the API layer maps
    it to HTTP 503 ``urn:problem:modulo:storage_exhausted`` so the transaction
    here rolls back and no phantom run is persisted.

    Pipeline lifecycle state gate (FAR-1528) — the SINGLE authority check
    for "may this pipeline start a run at all". Archived, soft-deleted and
    Paused (FAR-1530: run_enabled = FALSE) pipelines must not start runs
    from ANY origin (REST manual + rerun, MCP trigger_pipeline, webhook,
    replay, cron, polling, agent_signal, slack, variant, correction) — they
    all converge here, so this one gate covers them; never add a per-path
    pipeline-state check upstream. Read failures propagate (fail closed),
    same discipline as the pause gate below. Raises PipelineNotRunnableError
    (modulo.core.exceptions); the db->core edge is exempted under the
    db-does-not-import-core contract. Callers map it themselves: REST/MCP
    answer 409, the SAQ fire jobs (cron/polling/ongoing) and agent_signal
    return a typed skip. Note that most origins only REACH this gate for rows
    they can still see — SoftDeleteMixin already filters soft-deleted
    pipelines from REST/rerun entry reads (404 upstream), so this gate's
    reliable subjects are ARCHIVED and PAUSED pipelines (both stay visible).

    Deployment drain is an instance-wide admission freeze for sandbox work. A
    fire-originated run (see :data:`DRAIN_DEFERRABLE_TRIGGER_TYPES`) is not
    refused: ``admission_deferred`` comes back ``True`` and ``create_run``
    stamps ``admission_deferred_at`` on the row so the fire is persisted and
    re-dispatched after the drain releases. Every other origin
    raises ``DeploymentDrainError``.

    Guardrails kill-switch (FAR-223 item 9) — pinned at run start alongside
    the guardrail rows, never re-read mid-run. Defaults to OFF on read
    failure (the fail-closed direction for a data-safety control).

    Org-wide pause kill-switch — the SINGLE authority gate for
    trigger-initiated runs (webhook, replay, cron, polling, agent_signal).
    Manual runs (POST /runs, MCP trigger_pipeline), test_trigger
    (manual trigger), feedback correction, and variant runs pass
    (trigger_id None or an exempt type).

    The ORDER is load-bearing (cheapest and most authoritative first) and the
    kill-switch read sits before the pause gate, exactly as it did inline.

    Policy-floor component gate (FLOOR-04) — the policy decision point, the
    policy enforcement point and the egress mediator are required floor
    components. Absence of any one fails closed at mint with a named failure
    code and one sentence before any run row or job exists; there is no silent
    fallback to unguarded or unmediated execution.
    """
    require_floor_components()
    await _ensure_org_not_deleted(session, org_id)

    from farna.db.capacity import enforce_capacity_gate

    await enforce_capacity_gate()

    await _enforce_pipeline_state_gate(session, pipeline_id, org_id)
    await _enforce_snapshot_ownership_gate(session, snapshot_id=snapshot_id, pipeline_id=pipeline_id)
    admission_deferred = await _deployment_drain_defers(session, snapshot_id, trigger_type=trigger_type)
    guardrails_kill_switch = await _read_guardrails_kill_switch(session, org_id)
    await _enforce_pause_gate(
        session,
        org_id,
        trigger_id=trigger_id,
        trigger_type=trigger_type,
    )
    await _enforce_installation_binding_gate(session, snapshot_id)
    return guardrails_kill_switch, admission_deferred


async def _enforce_installation_binding_gate(
    session: AsyncSession,
    snapshot_id: uuid.UUID,
) -> None:
    """Reject an unbound required installation slot at the shared run-creation mint.

    Every run-creation origin converges on ``create_run``, so this single gate
    mints the frozen snapshot's execution-environment binding through the
    composition root before any run row is inserted and before any job can
    start. A snapshot with no bound profile, missing profile row or unresolvable
    provider fails closed with :class:`UnboundSlotError` naming the required
    slot and requirement; a capability-ineligible bound provider fails with
    :class:`BindingRefusedError`.
    """
    from farna.composition_root.binding_validation import validate_snapshot_installation_bindings

    bound_profile_id = (await session.execute(select(PipelineSnapshot.environment_profile_id).where(PipelineSnapshot.id == snapshot_id))).scalar_one_or_none()
    await validate_snapshot_installation_bindings(
        session,
        SimpleNamespace(environment_profile_id=bound_profile_id),
    )


async def _run_ingestion_guardrails(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    pipeline_id: uuid.UUID,
    run_id: uuid.UUID,
    payload: dict[str, Any],
    is_replay: bool | None,
    snapshot_id: uuid.UUID,
    guardrails_kill_switch: bool,
) -> tuple[_GuardrailInterception, list[Any]]:
    """Ingestion-edge guardrail interception + exhaustive per-seam coverage.

    Guardrail interception (FAR-208 item 2) — the ingestion edge. The
    two-phase pass runs BEFORE the run's input_payload is persisted, so
    persisted state is post-redaction. A block outcome creates the run as a
    TERMINAL check_failed run instead of a pending/executable one. Replays
    (is_replay=True) are detection-only — no act, no re-block (item 10).

    FAR-2054: exhaustive per-seam guardrail coverage, from what Modulo
    actually did at this seam. ``enforced`` is only reachable for a seam
    Modulo itself acted on (attested); a runtime-sourced fact never is.
    Enforcement suppression (kill-switch observe mode / detection-only replay)
    downgrades a controlled seam to ``degraded`` — evaluating without acting
    is not enforcement. A run blocked before dispatch (ingestion guardrail or
    policy-gate pin fingerprint) never reaches the runtime, so every seam is
    not_applicable (the policy-gate block path carries the same semantics:
    both surface as ``interception.blocked``).
    """
    interception = await _intercept_guardrails(
        session,
        _InterceptionRequest(
            org_id=org_id,
            pipeline_id=pipeline_id,
            run_id=run_id,
            payload=payload,
            is_replay=is_replay,
            snapshot_id=snapshot_id,
            guardrails_kill_switch=guardrails_kill_switch,
        ),
    )
    from farna.core.guardrails.coverage import derive_seam_coverage

    suppression_reason = _guardrail_suppression_reason(is_replay=is_replay, kill_switch=guardrails_kill_switch)
    seam_coverage = derive_seam_coverage(
        blocked_before_runtime=interception.blocked,
        ingestion_summary=interception.summary_json,
        output_guardrail_count=interception.output_guardrail_count,
        enforcement_suppressed_reason=suppression_reason,
    )
    return interception, seam_coverage


async def _resolve_run_creation_identity(
    session: AsyncSession,
    *,
    stored_payload: dict[str, Any],
    org_id: uuid.UUID,
    pipeline_id: uuid.UUID,
    run_id: uuid.UUID,
    trigger_type: str,
    parent_run_id: uuid.UUID | None,
    work_item_id: uuid.UUID | None,
    work_item_refs: list[dict[str, Any]] | None,
    thread_id: str | None,
    owner_team_id: uuid.UUID | None,
) -> _CreateRunIdentity:
    """Resolve the run's identity and canonical work-item refs at creation.

    MUTATES *stored_payload* in place (the run's ``input_hash`` is computed
    over the result): the wire ref channel is removed and the canonical set
    re-stamped, exactly as the inline create path did.

    FAR-153 / §15.1 — thread resolution: the resume path passes its parent's
    thread via the ``thread_id`` override so the child CONTINUES the parent's
    checkpoint; every other caller leaves the kwarg unset and gets the default
    fresh thread (a retry therefore runs its graph CLEAN).

    Per-org atomic counter (FAR-168) — never MAX(run_number)+1 on Postgres,
    which races under concurrent trigger dispatches.

    FAR-438 idempotency-key persistence: the run's STABLE logical identity
    (<pipeline_id>:<run_number>) is written once at create so a re-run that
    restores THIS run can READ it back and reuse the identical derived per-node
    keys (UNKNOWN-recovery dedupe). It is NEVER a per-replay run_id (a fresh
    UUID fork would mint a new key every re-run). run_idempotency_key validates
    the <id>:<number> shape so a buggy identity fails loudly at the persist
    boundary rather than silently storing a value that mints fresh keys. These
    helpers are local (DB layer) — the derivation that CONSUMES the stored value
    lives in modulo.core.pipeline_engine.idempotency (a module the DB layer
    must not import, per import-linter).

    Create-time journey stamping (FAR-142): resolve the chain anchor
    (explicit > adopted-from-parent > deterministic floor), canonicalise the
    work-item refs, and carry is_replay / variant_group_id verbatim. None of
    this is read back out of input_payload — system data flows via kwargs.

    FAR-794 slice 2a — refs supply channels + engine-assigned provenance.
    Precedence: explicit ``work_item_refs`` kwarg (trigger-engine extraction)
    > payload ``_work_item_refs`` carrier > the unprefixed wire alias. The
    wire ``source`` is NEVER trusted: every surviving entry is re-stamped
    with the channel's engine-assigned source (caller for manual/rerun,
    derived for every extraction-driven channel).

    Required-refs gate (FAR-794 slice 2a): a pipeline that declares
    ``work_item_refs_required`` refuses a delivery that supplied none. The
    flag is only queried when the canonical set is empty, so the hot path
    (refs present) pays no extra round-trip.

    Caller admission cap (FAR-794 item 7): caller-provenanced refs over the
    unified ``work_item_refs_cap`` raise ``WorkItemRefsCapExceededError``
    before admission.
    """
    resolved_thread_id = thread_id if thread_id is not None else f"{org_id}:{run_id}"
    assigned_source = assigned_source_for_trigger(trigger_type)
    wire_refs = _harvest_wire_refs(stored_payload)
    supplied_refs = work_item_refs if work_item_refs is not None else wire_refs
    canonical_refs = _canonicalise_ref_entries(supplied_refs, force_source=assigned_source)
    if canonical_refs is not None:
        caller_supplied = sum(1 for entry in canonical_refs if entry.get("source") == "caller")
        if caller_supplied:
            cap = work_item_refs_cap()
            if caller_supplied > cap:
                raise WorkItemRefsCapExceededError(limit=cap, submitted=caller_supplied)
    run_number = await _allocate_run_number(session, org_id)
    idempotency_key = run_idempotency_key(run_idempotency_ref(pipeline_id, run_number))
    resolved_work_item_id = await _resolve_work_item_id(
        session,
        org_id=org_id,
        run_id=run_id,
        parent_run_id=parent_run_id,
        explicit=work_item_id,
    )

    # Re-stamp the canonical refs into the stored payload so they fold into
    # ``input_hash`` and survive coalesce identity. The wire carrier is
    # removed first: a forged/unparseable ``_work_item_refs`` must never
    # persist verbatim — only engine-canonicalised entries (or nothing) may.
    stored_payload.pop(WORK_ITEM_REFS_KEY, None)
    if canonical_refs is not None:
        stored_payload[WORK_ITEM_REFS_KEY] = sort_canonical_refs(canonical_refs)

    if canonical_refs is None and await _read_work_item_refs_required(session, pipeline_id):
        raise WorkItemRefsRequiredError(pipeline_id)

    resolved_owner_team_id = await _resolve_owner_team_id(session, owner_team_id, pipeline_id)
    return _CreateRunIdentity(
        thread_id=resolved_thread_id,
        run_number=run_number,
        idempotency_key=idempotency_key,
        work_item_id=resolved_work_item_id,
        work_item_refs=canonical_refs,
        owner_team_id=resolved_owner_team_id,
    )


async def _read_snapshot_capture_source(
    session: AsyncSession,
    *,
    snapshot_id: uuid.UUID,
    pipeline_id: uuid.UUID,
    trigger_type: str,
) -> tuple[str | None, dict[str, Any], Any, Any, Any, Any]:
    """Read the frozen snapshot's execution origin and allowlisted capture configuration.

    The run executes its FROZEN snapshot (``snapshot_id``), never the live
    pipeline, so the classification reads THAT snapshot's graph — the same
    source every other run-scoped graph read uses (see
    ``_run_declares_single_pr_per_run``). The same indexed PK SELECT supplies
    the configuration-snapshot capture fields, so create_run performs one read
    for both; it also carries the snapshot's ``config_json`` so run-binding
    mint pins the same endpoint-profile selection that was frozen with the run.

    An absent snapshot row or an unreadable graph degrades to NULL ("origin
    not recorded") — an unproven origin must never be claimed as
    ``dispatched``. In production the row cannot be absent: ``snapshot_id`` is
    NOT NULL with a RESTRICT FK. A DB error on the read is NOT swallowed (no
    silent failure path): it fails run creation loudly instead of persisting a
    run whose externally-executed work would read as Modulo-executed.
    """
    row = (
        await session.execute(
            select(
                PipelineSnapshot.graph_json,
                PipelineSnapshot.environment_profile_id,
                PipelineSnapshot.default_autonomy_level,
                PipelineSnapshot.max_autonomy_level,
                PipelineSnapshot.model_backend_pins_json,
                PipelineSnapshot.config_json,
            ).where(PipelineSnapshot.id == snapshot_id)
        )
    ).one_or_none()
    if row is None:
        graph_json = None
        execution_origin = None
        environment_profile_id = None
        default_autonomy_level = None
        max_autonomy_level = None
        model_backend_pins_json = None
        pipeline_config = None
    else:
        graph_json = row.graph_json
        execution_origin = EXECUTION_ORIGIN_DISPATCHED if graph_contains_dispatch(graph_json) else None
        environment_profile_id = row.environment_profile_id
        default_autonomy_level = row.default_autonomy_level
        max_autonomy_level = row.max_autonomy_level
        model_backend_pins_json = row.model_backend_pins_json
        pipeline_config = row.config_json
    payload = configuration_snapshot_payload(
        snapshot_id=snapshot_id,
        pipeline_id=pipeline_id,
        trigger_type=trigger_type,
        execution_origin=execution_origin,
        environment_profile_id=environment_profile_id,
        default_autonomy_level=default_autonomy_level,
        max_autonomy_level=max_autonomy_level,
        graph_json=graph_json,
    )
    return execution_origin, payload, graph_json, environment_profile_id, model_backend_pins_json, pipeline_config


async def _resolve_run_queue_priority(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    pipeline_id: uuid.UUID,
    parent_run_id: uuid.UUID | None,
    run_id: uuid.UUID,
) -> int:
    if parent_run_id is not None:
        parent_row = (await session.execute(select(Run.id, Run.queue_priority).where(Run.id == parent_run_id, Run.organisation_id == org_id))).one_or_none()
        if parent_row is None:
            raise QueuePriorityError(f"queue_priority for run {run_id} could not inherit: parent run {parent_run_id} was not found in organisation {org_id}")
        return validate_queue_priority(parent_row.queue_priority, field="queue_priority", run_id=parent_row.id)
    pipeline_row = (await session.execute(select(Pipeline.id, Pipeline.queue_priority).where(Pipeline.id == pipeline_id, Pipeline.organisation_id == org_id))).one_or_none()
    if pipeline_row is None:
        _log.warning(
            "create_run.queue_priority_pipeline_absent pipeline=%s run=%s",
            pipeline_id,
            run_id,
        )
        return QUEUE_PRIORITY_DEFAULT
    return validate_queue_priority(pipeline_row.queue_priority, field="queue_priority", pipeline_id=pipeline_row.id)


def _build_created_run(
    *,
    run_id: uuid.UUID,
    org_id: uuid.UUID,
    pipeline_id: uuid.UUID,
    snapshot_id: uuid.UUID,
    trigger_type: str,
    execution_origin: str | None,
    queue_priority: int,
    stored_payload: dict[str, Any],
    identity: _CreateRunIdentity,
    options: _CreateRunOptionsView,
    interception: _GuardrailInterception,
    seam_coverage: list[Any],
    admission_deferred: bool = False,
) -> Run:
    """Construct the pending ``Run`` row from the resolved creation state.

    ``admission_deferred`` stamps ``admission_deferred_at`` when an active
    deployment drain deferred this fire-originated run's admission.
    A guardrail-blocked run becomes terminal at creation and is NOT stamped:
    it never needs a dispatch, so holding it for the drain would be a lie.
    """
    stored_trigger_type = OBSERVABILITY_ALERT_STORED_TYPE if trigger_type == OBSERVABILITY_ALERT_TRIGGER_TYPE else trigger_type
    run = Run(
        id=run_id,
        organisation_id=org_id,
        pipeline_id=pipeline_id,
        snapshot_id=snapshot_id,
        stored_trigger_type=stored_trigger_type,
        alert_provider=options.alert_provider,
        execution_origin=execution_origin,
        queue_priority=validate_queue_priority(queue_priority, field="queue_priority", run_id=run_id),
        input_hash=_input_hash(stored_payload),
        input_payload=stored_payload,
        account_id=options.account_id,
        trigger_id=options.trigger_id,
        owner_team_id=identity.owner_team_id,
        langgraph_thread_id=identity.thread_id,
        parent_run_id=options.parent_run_id,
        run_group_id=options.run_group_id,
        run_group_kind=options.run_group_kind,
        run_number=identity.run_number,
        rate_limit_key=options.rate_limit_key,
        idempotency_key=identity.idempotency_key,
        work_item_id=identity.work_item_id,
        work_item_refs=identity.work_item_refs,
        is_replay=options.is_replay,
        variant_group_id=options.variant_group_id,
        batch_id=options.batch_id,
        variant_config_snapshot=options.variant_config_snapshot,
        guardrail_summary_json=interception.summary_json,
        seam_coverage_json=[statement.model_dump(mode="json") for statement in seam_coverage],
    )
    if interception.blocked:
        _stamp_guardrail_blocked_run(run, interception.block_message)
    elif admission_deferred:
        run.admission_deferred_at = datetime.now(UTC)
    return run


async def _insert_created_run(
    session: AsyncSession,
    run: Run,
    *,
    pipeline_id: uuid.UUID,
    rate_limit_key: str | None,
) -> None:
    """Insert the run row inside its own SAVEPOINT.

    Commit the insert inside a savepoint so that, on the async/Postgres
    backend, a concurrent rate-limit conflict aborts only the nested
    transaction (not the outer one). Without this the failed flush leaves
    the outer transaction in a failed/aborted state, and the caller's
    ``except RateLimitConflictError`` handler can no longer write its
    rate-limit TriggerEvent (its own flush raises PendingRollbackError).

    ``session.add(run)`` must live INSIDE the savepoint: a savepoint
    rollback restores the session's pending-insert queue, so on conflict
    the ``run`` row is dropped from the queue and the outer transaction
    stays clean. Adding it OUTSIDE would leave the failed run pending,
    so the caller's next flush re-inserts it, conflicts *outside* any
    savepoint, and aborts the whole transaction (PendingRollbackError).
    """
    try:
        async with session.begin_nested():
            session.add(run)
            await session.flush()
    except IntegrityError as exc:
        if rate_limit_key is not None and _is_unique_violation(exc):
            raise RateLimitConflictError(
                pipeline_id=pipeline_id,
                rate_limit_key=rate_limit_key,
            ) from exc
        raise


async def _finalise_created_run(
    session: AsyncSession,
    run: Run,
    *,
    org_id: uuid.UUID,
    run_id: uuid.UUID,
    interception: _GuardrailInterception,
    canonical_refs: list[dict[str, Any]] | None,
) -> None:
    """Post-insert side writes for a created run.

    Guardrail evidence, then journey hydration (mint-only, fail-open: a journey
    write failure must NEVER abort create_run — a lost create-stamp is
    recoverable at finalise via the deterministic canonical id), then the
    blocked-run compensation for a guardrail-blocked create.
    """
    if interception.results:
        await _persist_guardrail_check_results(
            session,
            org_id=org_id,
            run_id=run_id,
            guardrail_results=interception.results,
            guardrail_observed_by_check=interception.observed_by_check,
            owner_team_id=run.owner_team_id,
        )
    await _hydrate_journeys(session, org_id, canonical_refs)
    if interception.blocked:
        await _compensate_blocked_run_best_effort(
            session,
            run,
            run_id=run_id,
            guardrail_block_message=interception.block_message,
            guardrail_blocking_check_name=interception.blocking_check_name,
        )


async def coalesce_pending_run(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    pipeline_id: uuid.UUID,
    coalesce_key: str,
    input_payload: dict[str, Any],
    trigger_type: str | None = None,
) -> Run | None:
    """Fold a new trigger delivery into the pipeline's UNSTARTED pending run (FAR-604).

    Latest-wins queue coalescing: when a *pending* run for the same
    (pipeline, coalesce key) already exists, its input payload is UPDATED in
    place and ``created_at`` bumped (refreshing age-based sweeps and the
    backpressure window) instead of inserting a new row — Housekeeper-style
    re-dispatch churn (same PR re-delivered every 15 min) coalesces onto one
    pending run instead of ratcheting the queue. Returns the updated run, or
    ``None`` when no coalesce target exists (the caller inserts a fresh run).

    Only never-claimed, never-started ``status='pending'`` rows are folded —
    a run that already started (or a terminal row) is never mutated.
    ``claim_count = 0`` AND ``started_at IS NULL`` enforce "unstarted" (FAR-1623):
    a claimed run reset to ``pending`` for re-dispatch (FAR-779/812 heartbeat
    recovery) carries ``claim_count >= 1`` and must survive until the
    dispatcher re-claims it, so it is never a coalesce target — folding it
    would overwrite the input payload of a run the retry path is about to
    dispatch. ``FOR UPDATE SKIP LOCKED`` on
    PostgreSQL: a run currently being dispatched is skipped and a fresh run
    is inserted (safe fallback, no blocked delivery). Non-PostgreSQL backends
    match the key in Python over a bounded candidate scan. The candidate
    match binds ``organisation_id`` explicitly (FAR-604 F7): on Postgres the
    GUC-pinned RLS context scopes the query, but the explicit org predicate
    means a fold can never cross tenants even if the session context is
    wrong — and on non-PostgreSQL backends (no RLS) it is the ONLY org
    guard.

    FAR-794 slice 2a: the surviving run's work-item refs are merged with the
    new delivery's (rank-guarded union — provenance never downgrades), the
    merged set is re-stamped into the stored payload (folding into
    ``input_hash``) and written back to ``run.work_item_refs``, and the
    pipeline's ``work_item_refs_required`` flag is evaluated against the
    MERGED set (a required pipeline stays satisfied as long as either
    delivery carried refs). *trigger_type* assigns the new delivery's
    provenance; it defaults to ``derived`` — every current coalesce caller is
    an extraction-driven channel, so absent information degrades
    conservatively.

    The stored payload is the strip + key-inject shape ``create_run`` would
    have persisted, and ``input_hash`` is recomputed from it.
    """
    stored_payload = _strip_reserved_keys(input_payload)
    stored_payload[_COALESCE_KEY_FIELD] = coalesce_key
    stored_payload = _scrub_run_input_payload(stored_payload)

    run = await _find_coalesce_target(session, org_id=org_id, pipeline_id=pipeline_id, coalesce_key=coalesce_key)
    if run is None:
        return None

    merged_refs = await _merge_coalesced_work_item_refs(
        session,
        run,
        stored_payload=stored_payload,
        pipeline_id=pipeline_id,
        trigger_type=trigger_type,
    )

    stored_payload.pop(WORK_ITEM_REFS_KEY, None)
    if merged_refs is not None:
        stored_payload[WORK_ITEM_REFS_KEY] = merged_refs
    run.input_payload = stored_payload
    run.input_hash = _input_hash(stored_payload)
    run.work_item_refs = merged_refs
    run.created_at = datetime.now(UTC)
    # Mint any newly-seen (kind, ref) from the merged set — mint-only +
    # rank-guarded, fail-open (a journey write failure never aborts the fold).
    await _hydrate_journeys(session, org_id, merged_refs)
    await session.flush()
    return run


async def _find_coalesce_target(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    pipeline_id: uuid.UUID,
    coalesce_key: str,
) -> Run | None:
    """Select the pipeline's unstarted pending run for *coalesce_key* (FAR-604).

    ``FOR UPDATE SKIP LOCKED`` on PostgreSQL: a run currently being dispatched is
    skipped and a fresh run is inserted (safe fallback, no blocked delivery).
    Non-PostgreSQL backends match the key in Python over a bounded candidate
    scan. The candidate match binds ``organisation_id`` explicitly (FAR-604 F7):
    on Postgres the GUC-pinned RLS context scopes the query, but the explicit
    org predicate means a fold can never cross tenants even if the session
    context is wrong — and on non-PostgreSQL backends (no RLS) it is the ONLY
    org guard.
    """
    dialect = await _get_dialect_name(session)
    if dialect == "postgresql":
        stmt = (
            select(Run)
            .where(
                Run.pipeline_id == pipeline_id,
                Run.status == "pending",
                # FAR-1623: only a NEVER-claimed, NEVER-started pending run is
                # a coalesce target. A claimed-then-reset run (claim_count >= 1,
                # FAR-779 heartbeat recovery) is pending again but the
                # dispatcher is about to re-claim it — folding it would
                # overwrite its input payload mid-retry.
                Run.claim_count == 0,
                Run.started_at.is_(None),
                Run.cancellation_requested.is_(False),
                Run.organisation_id == org_id,
                func.jsonb_extract_path_text(Run.input_payload, _COALESCE_KEY_FIELD) == coalesce_key,
            )
            .order_by(Run.created_at.desc())
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        return (await session.execute(stmt)).scalar_one_or_none()
    candidates = (
        (
            await session.execute(
                select(Run)
                .where(
                    Run.pipeline_id == pipeline_id,
                    Run.status == "pending",
                    # FAR-1623: never-claimed, never-started only — see the
                    # Postgres branch above for the rationale.
                    Run.claim_count == 0,
                    Run.started_at.is_(None),
                    Run.cancellation_requested.is_(False),
                    Run.organisation_id == org_id,
                )
                .order_by(Run.created_at.desc())
                .limit(_COALESCE_CANDIDATE_LIMIT)
            )
        )
        .scalars()
        .all()
    )
    return next(
        (r for r in candidates if getattr(r, "organisation_id", None) == org_id and getattr(r, "claim_count", 0) == 0 and getattr(r, "started_at", None) is None and read_coalesce_key(r.input_payload) == coalesce_key),
        None,
    )


async def _merge_coalesced_work_item_refs(
    session: AsyncSession,
    run: Run,
    *,
    stored_payload: dict[str, Any],
    pipeline_id: uuid.UUID,
    trigger_type: str | None,
) -> list[dict[str, Any]] | None:
    """Rank-guarded union of the pending run's refs with the new delivery's.

    FAR-794 slice 2a — the wire ``source`` is never trusted: the new entries are
    re-stamped with the channel's engine-assigned source before the union. The
    pipeline's ``work_item_refs_required`` flag is evaluated against the MERGED
    set, so a required pipeline stays satisfied as long as either delivery
    carried refs.
    """
    assigned_source = assigned_source_for_trigger(trigger_type)
    wire_refs = _harvest_wire_refs(stored_payload)
    new_canonical = _canonicalise_ref_entries(wire_refs, force_source=assigned_source)
    merged_refs = _merge_rank_guarded_refs(run.work_item_refs, new_canonical)
    if merged_refs is None and await _read_work_item_refs_required(session, pipeline_id):
        raise WorkItemRefsRequiredError(pipeline_id)
    return merged_refs


async def get_pipeline_queue_depth(session: AsyncSession, pipeline_id: uuid.UUID) -> tuple[int, datetime | None]:
    """Return ``(pending_run_count, oldest_pending_created_at)`` for a pipeline.

    The queue-depth signal for the FAR-604 dispatcher backpressure gate:
    unstarted ``pending`` runs (cancellation-requested rows excluded, matching
    the active-run counters). ``(0, None)`` when the queue is empty.
    """
    stmt = (
        select(func.count(), func.min(Run.created_at))
        .select_from(Run)
        .where(
            Run.pipeline_id == pipeline_id,
            Run.status == "pending",
            Run.cancellation_requested.is_(False),
        )
    )
    row = (await session.execute(stmt)).one()
    return int(row[0] or 0), row[1]


async def get_run(session: AsyncSession, run_id: uuid.UUID, *, organisation_id: uuid.UUID | None = None) -> Run | None:
    """Fetch a single run by ID.

    Defence-in-depth: when *organisation_id* is provided, the query also
    filters on ``organisation_id`` so cross-tenant access is impossible even
    if RLS is misconfigured. RLS-based callers (routes that already call
    ``set_rls_org``) may omit it, but API-facing callers SHOULD pass it.
    """
    stmt = select(Run).where(Run.id == run_id)
    if organisation_id is not None:
        stmt = stmt.where(Run.organisation_id == organisation_id)
    result = await session.execute(stmt)
    return result.scalar_one_or_none()


# Heavy per-run payload columns that NO list consumer reads. Each is written by
# the executor (outputs, telemetry, compensation/classification records, sandbox
# dispatch state) and can carry megabytes per row on sandbox-heavy orgs, so the
# runs-list SELECT must omit them entirely (deferred columns are excluded from
# the emitted SQL — the DB never detoasts them for a 20-row page).
#
# Deliberately NOT deferred:
# * ``input_payload`` — masked into every REST list item (runs.py _build_list_item).
#
# FAR-583 (B2c): the three runs blob columns (outputs_json / node_telemetry_json /
# raw_output_markers) are NOT part of this ORM's select surface (B1 cut the ORM
# mapping; the drop migration 0215 removed the columns from the DB);
# the run_node_outputs store carries the payloads now.
#
# ``cost_breakdown`` IS deferred. Its only list-path reader is the MCP
# ``modulo://pipelines/{id}/runs`` resource (mcp_server._format_run_line), which
# now loads it through ``get_run_cost_breakdowns`` — ONE awaited query keyed by
# run id. Note a plain attribute read of a deferred column is never viable here:
# under asyncio the implicit lazy load raises ``MissingGreenlet`` even while the
# session is open, so the value must be loaded by an awaited query (or
# ``session.refresh``), not merely read "before the session closes".
# Every consumer of ``list_runs`` (REST runs route, MCP list_runs tool, MCP
# pipeline-runs resource, viewmodel RunSummary) was audited against this tuple —
# test_runs_list_query_deferral.py pins it.
_RUNS_LIST_DEFERRED_COLUMNS: tuple[str, ...] = (
    "node_token_usage",
    "cost_breakdown",
    "run_classification",
    "blocked_partial_summary",
    "guardrail_summary_json",
    "work_item_refs",
    "variant_config_snapshot",
    "sandbox_dispatch_state",
)


def _runs_list_scope_filters(
    *,
    organisation_id: uuid.UUID,
    team_id: uuid.UUID | None,
    account_id: uuid.UUID | None,
) -> list[Any]:
    """Tenant / team boundary predicates shared by the runs list queries.

    The organisation predicate is ALWAYS applied (FAR-2689 made it
    non-optional so cross-tenant access is impossible even if RLS is
    misconfigured). A team-scoped caller sees runs for its own team's pipelines
    plus org-level pipelines (no owner team) — the same boundary the MCP guard
    applies. The run's stamped owner is the source of truth; runs predating the
    create-time stamp (NULL) fall back to the pipeline's owner so a NULL stamp
    can never widen the boundary. Viewer reads are bounded by the account's team
    memberships rather than a team-scoped credential boundary (``run.list`` is
    viewer-reachable), using the same effective owner so a NULL run stamp can
    never widen the boundary.
    """
    clauses: list[Any] = [Run.organisation_id == organisation_id]
    if team_id is not None:
        effective_owner = func.coalesce(Run.owner_team_id, Pipeline.owner_team_id)
        clauses.append(team_scope_clause(effective_owner, team_id))
    elif account_id is not None:
        effective_owner = func.coalesce(Run.owner_team_id, Pipeline.owner_team_id)
        clauses.append(account_team_scope_clause(effective_owner, account_id))
    return clauses


def _runs_list_attribute_filters(
    *,
    pipeline_id: uuid.UUID | None,
    status: str | None,
    trigger_type: str | None,
    search: str | None,
    created_after: datetime | None = None,
    variant_group_id: uuid.UUID | None,
    batch_id: uuid.UUID | None,
) -> list[Any]:
    """Column-narrowing predicates shared by the runs list queries."""
    clauses: list[Any] = []
    if pipeline_id is not None:
        clauses.append(Run.pipeline_id == pipeline_id)
    if status is not None:
        clauses.append(Run.status == status)
    if trigger_type is not None:
        clauses.append(Run.trigger_type == trigger_type)
    if search is not None:
        escaped = search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        clauses.append(Pipeline.name.ilike(f"%{escaped}%", escape="\\"))
    if created_after is not None:
        # A naive datetime is interpreted as UTC so the comparison is a single
        # deterministic instant regardless of the database session timezone.
        cutoff = created_after if created_after.tzinfo is not None else created_after.replace(tzinfo=UTC)
        clauses.append(Run.created_at >= cutoff)
    if variant_group_id is not None:
        clauses.append(Run.variant_group_id == variant_group_id)
    if batch_id is not None:
        clauses.append(Run.batch_id == batch_id)
    return clauses


async def list_runs(
    session: AsyncSession,
    *,
    organisation_id: uuid.UUID,
    pipeline_id: uuid.UUID | None = None,
    status: str | None = None,
    trigger_type: str | None = None,
    search: str | None = None,
    created_after: datetime | None = None,
    page: int = 1,
    page_size: int = 20,
    cursor: str | None = None,
    team_id: uuid.UUID | None = None,
    account_id: uuid.UUID | None = None,
    variant_group_id: uuid.UUID | None = None,
    batch_id: uuid.UUID | None = None,
) -> PageResult[Run]:
    """List runs for one organisation with optional attribute filtering.

    The organisation predicate is MANDATORY (FAR-2689, closing on this helper
    the same class FAR-2684/FAR-2686 swept elsewhere): the query always filters
    on ``organisation_id`` so cross-tenant reads are impossible even if RLS is
    misconfigured. ``runs.organisation_id`` is NOT NULL and every row belongs to
    exactly one org (there is no shared/sentinel org), so the clamp hides
    nothing it should show. The parameter has no default deliberately — the
    earlier optional shape let a future caller silently regress to an RLS-only
    read.

    ``variant_group_id`` and ``batch_id`` narrow to a variant group's runs or a
    single fired batch (FAR-332 3e).

    Heavy payload columns (see ``_RUNS_LIST_DEFERRED_COLUMNS``) are deferred so
    a page SELECT never detoasts megabyte-scale JSONB the responses never read.
    """
    filters = _runs_list_scope_filters(
        organisation_id=organisation_id,
        team_id=team_id,
        account_id=account_id,
    ) + _runs_list_attribute_filters(
        pipeline_id=pipeline_id,
        status=status,
        trigger_type=trigger_type,
        search=search,
        created_after=created_after,
        variant_group_id=variant_group_id,
        batch_id=batch_id,
    )
    q = (
        select(Run)
        .options(
            selectinload(Run.pipeline),
            *(defer(getattr(Run, name)) for name in _RUNS_LIST_DEFERRED_COLUMNS),
        )
        .join(Pipeline, Run.pipeline_id == Pipeline.id, isouter=False)
        .where(Pipeline.deleted_at.is_(None), *filters)
    )
    count_q = select(func.count()).select_from(Run).join(Pipeline, Run.pipeline_id == Pipeline.id, isouter=False).where(Pipeline.deleted_at.is_(None), *filters)

    if cursor is not None:
        paginator = CursorPaginator()
        cp = await paginator.paginate(
            session,
            q,
            cursor=cursor,
            limit=page_size,
            model=Run,
            compute_total=True,
        )
        return PageResult(
            items=cp.items,
            total=cp.total or 0,
            page=page,
            page_size=page_size,
            next_cursor=cp.next_cursor,
            has_more=cp.has_more,
        )

    offset = (page - 1) * page_size
    try:
        total = (await session.execute(count_q)).scalar_one_or_none() or 0
    except ProgrammingError:
        return PageResult(items=[], total=0, page=page, page_size=page_size)
    items = list((await session.execute(q.order_by(Run.created_at.desc()).offset(offset).limit(page_size))).scalars())
    has_more = (offset + len(items)) < total
    return PageResult(items=items, total=total, page=page, page_size=page_size, has_more=has_more)


_COST_ROLLUP_QUANTUM = Decimal("0.000001")


async def get_child_run_rollup(
    session: AsyncSession,
    parent_run_ids: list[uuid.UUID],
) -> dict[uuid.UUID, tuple[Decimal, int]]:
    """Roll up child-run cost AND count per parent run.

    ONE ``GROUP BY`` query returning ``{parent_run_id: (total_cost, count)}``
    so callers avoid N+1 aggregation over the runs list. Parents with no
    children -- or only NULL-cost children -- are absent from the dict; callers
    treat a missing key as ``(0, 0)``. NULL ``total_cost_usd`` children
    contribute 0 to the SUM. Cost values are quantized to 6 decimal places to
    match the ``Numeric(14, 6)`` column scale.
    """
    if not parent_run_ids:
        return {}
    result = await session.execute(
        select(
            Run.parent_run_id,
            func.coalesce(func.sum(Run.total_cost_usd), 0),
            func.count().label("child_count"),
        )
        .where(Run.parent_run_id.in_(parent_run_ids))
        .group_by(Run.parent_run_id)
    )
    rollup: dict[uuid.UUID, tuple[Decimal, int]] = {}
    for parent_id, cost, count in result.all():
        rollup[uuid.UUID(str(parent_id))] = (
            Decimal(str(cost)).quantize(_COST_ROLLUP_QUANTUM),
            int(count),
        )
    return rollup


async def get_run_cost_breakdowns(
    session: AsyncSession,
    run_ids: list[uuid.UUID],
) -> dict[uuid.UUID, Any]:
    """Fetch ``cost_breakdown`` for the given runs in ONE awaited query.

    ``cost_breakdown`` is deferred by :func:`list_runs`
    (``_RUNS_LIST_DEFERRED_COLUMNS``), so list-path consumers that need it must
    load it explicitly. A plain attribute read on a deferred column is NOT an
    option under asyncio: the implicit lazy load attempts IO outside a greenlet
    and raises ``MissingGreenlet`` — this happens even while the session is
    still open, so "read it before the session closes" does not help. Only an
    awaited load (this query, or ``session.refresh``) works.

    Returns ``{run_id: cost_breakdown}`` for every requested run, including
    runs whose breakdown is ``NULL`` (mapped to ``None``); callers treat a
    missing key as ``None``. ONE query for the whole page — never a per-row
    load (avoids N+1).
    """
    if not run_ids:
        return {}
    result = await session.execute(select(Run.id, Run.cost_breakdown).where(Run.id.in_(run_ids)))
    return {uuid.UUID(str(run_id)): breakdown for run_id, breakdown in result.all()}


_COST_BREAKDOWN_SENTINEL: Any = object()


def _json_bind(value: Any) -> str | bytes | None:
    """Serialize a JSON-typed fenced-write param for asyncpg binding.

    asyncpg's default ``json`` codec accepts only ``str``/``bytes`` — a raw
    dict/list bound to ``CAST(:p AS json)`` raises ``DataError``. The fenced
    statement casts the serialized string to json, so dicts/lists are encoded
    here (mirroring SQLAlchemy's ORM ``JSON`` type serialization) while
    already-serialized strings pass through unchanged.
    """
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, bytes):
        return value.decode()
    return json.dumps(value)


@dataclass
class _RunStatusUpdate:
    """Grouped optional field updates for a run-status write.

    Carried by :func:`update_run_status` into both the ORM path and the fenced
    variant so the status-write machinery never threads a dozen scalar params.
    ``cost_breakdown`` defaults to the ``_COST_BREAKDOWN_SENTINEL`` ("leave
    alone"); passing ``None`` writes an explicit NULL.
    """

    error_code: str | None = None
    error_detail: str | None = None
    total_tokens: int | None = None
    total_cost_usd: Decimal | None = None
    cost_breakdown: Any = _COST_BREAKDOWN_SENTINEL
    node_token_usage: dict[str, Any] | None = None
    outputs_json: dict[str, Any] | None = None
    node_telemetry_json: dict[str, Any] | None = None
    claimed_by: str | None = None
    clear_error_code: bool = False
    claim_token: str | None = None
    from_status: str | None = None
    not_status: str | None = None
    # FAR-1831: refund the ONE claim a capacity-denied resume consumed, in the
    # same fenced write that resets the run. A capacity denial is not a real
    # attempt (the executor never ran a node), so charging it against the
    # ``claim_count`` budget would let repeated denials exhaust the claim cap and
    # permanently strand a run whose HITL decision is already committed. The
    # refund is a single decrement (never a reset), so a genuine poison run —
    # whose claim is consumed on a NON-capacity failure and is never refunded —
    # still reaches the cap and terminalises. Only valid on the fenced (claim
    # token) path: the refund is fenced to the claim it is refunding.
    refund_claim_count: bool = False


#: Option names and defaults of :func:`update_run_status`, read from the
#: ``_RunStatusUpdate`` dataclass so its field set stays the ONE declaration of
#: the option surface (the ``UpdateRunStatusOptions`` TypedDict mirrors it for
#: call-site type checking). Deriving the keys keeps this module free of
#: payload-key string literals, which the FAR-583 raw-text lens flags as
#: possible legacy-blob-column SQL.
_RUN_STATUS_UPDATE_OPTION_DEFAULTS: dict[str, Any] = {field.name: field.default for field in fields(_RunStatusUpdate)}


#: Stall bound for the fail-closed marker write below. Deliberately a
#: MODULE-LOCAL value mirroring ``classify._CLASSIFICATION_WRITE_TIMEOUT_SECONDS``
#: (30s) rather than an import of it: this module is the fallback for when
#: importing ``classify`` itself raised, so it may not reach into that module
#: (and the ``db-does-not-import-core`` contract forbids a new core import
#: either) — the value is duplicated on purpose, the shape it protects is held
#: in lockstep by the anti-drift test in test_run_classification.py.
_MARKER_WRITE_TIMEOUT_SECONDS = 30.0


async def _write_unclassified_classification(session: AsyncSession, run: Run) -> None:
    """Fail-closed marker write for a terminal run the classifier could not process.

    Called when importing/calling the classifier itself failed — the classifier
    module may be the very thing that raised, so this write is fully
    self-contained (no ``classify`` import). A terminal run must NEVER commit
    with ``run_classification = NULL`` (a missing record breaks the FAR-190
    walk); the ``unclassified`` marker is what keeps the walk alive.
    Best-effort and NEVER raises (cancellation excepted).

    Structurally mirrors its twin ``classify._write_unclassified_marker``: the
    UPDATE runs inside a SAVEPOINT so a server-side statement error rolls back
    ONLY this write — a bare ``try/except`` cannot un-poison the caller's
    aborted Postgres transaction, whose commit would then silently roll back
    the already-flushed terminal status (the hazard documented on
    :func:`_enforce_one_pr_per_run`) — and the statement is bounded by
    ``_MARKER_WRITE_TIMEOUT_SECONDS`` so a stalled UPDATE cannot block
    terminalization indefinitely (asyncpg sets no ``command_timeout``).
    """

    async def _do() -> Any:
        async with session.begin_nested():
            return await session.execute(
                update(Run)
                .where(Run.id == run.id)
                .values(
                    run_classification={
                        "value": "unclassified",
                        "reason": "classifier_error",
                        "delivered_pr_urls": [],
                        "computed_at": datetime.now(UTC).isoformat(),
                        "work_intact": None,
                        "declared_success_nodes": 0,
                        # FAR-1336: provenance/confidence values are literals on
                        # purpose — this module must stay self-contained (no
                        # ``classify`` import, see the docstring above). The shape
                        # is held in lockstep with ``classify._unclassified_marker_dict``
                        # by an anti-drift test in test_run_classification.py.
                        # The confidence value is ``agent_reported`` (FAR-1388
                        # renamed the vocabulary); rows persisted before that
                        # rename carry the pre-rename spelling, are never
                        # backfilled, and readers tolerate both spellings, so
                        # this fresh marker never needs the old one.
                        "pr_url_provenance": {},
                        "delivery_confidence": "agent_reported",
                    }
                )
            )

    try:
        await asyncio.wait_for(_do(), timeout=_MARKER_WRITE_TIMEOUT_SECONDS)
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.exception("classification.marker_fallback_failed run=%s", run.id)


def _reservation_actual_usd(value: object) -> Decimal | None:
    return coerce_decimal_or_none(value, non_negative=True)


async def _settle_reservation_best_effort(
    session: AsyncSession,
    *,
    run_id: uuid.UUID,
    actual_usd: Decimal | None,
) -> None:
    try:
        async with session.begin_nested():
            await settle_run_budget(session, run_id=run_id, actual_usd=actual_usd)
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.warning("run_budget.release_failed run=%s", run_id, exc_info=True)


async def _release_reservation_for_terminal_run(session: AsyncSession, run: Run) -> None:
    run_id = getattr(run, "id", None)
    if not isinstance(run_id, uuid.UUID):
        return
    await _settle_reservation_best_effort(
        session,
        run_id=run_id,
        actual_usd=_reservation_actual_usd(getattr(run, "total_cost_usd", None)),
    )


async def _classify_terminal_run(session: AsyncSession, run: Run) -> None:
    """Terminal-write hooks: run-outcome classification (FAR-189) + the
    one-PR-per-run delivery-contract enforcement (FAR-1274).

    Best-effort and NEVER raises (cancellation excepted). Imported lazily so
    the classification machinery stays off the hot CRUD import path (the vast
    majority of ``update_run_status`` calls are non-terminal). The import AND
    the call are guarded: a classifier import failure must not roll back the
    terminal status write that already flushed — on any failure an
    ``unclassified`` marker is written directly instead. All callers gate on
    ``TERMINAL_STATUSES`` before invoking, so the status guard lives only in
    ``classify_and_persist_run`` (the shared entry point).

    The second hook (:func:`_enforce_one_pr_per_run`) deliberately rides THIS
    function rather than each of the four terminal writers individually: one
    call site means every terminalizer that funnels through ``db.crud.run``
    gets the guarantee, and a caller that stubs out classification (tests)
    stubs the whole terminal-hook pair.
    """
    await _release_reservation_for_terminal_run(session, run)
    try:
        from farna.core.pipeline_engine.classify import classify_and_persist_run

        await classify_and_persist_run(session, run)
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.exception("classification.import_or_call_failed run=%s", run.id)
        await _write_unclassified_classification(session, run)
    await _enforce_one_pr_per_run(session, run)


# ---------------------------------------------------------------------------
# FAR-1274 — one-PR-per-run: POST-RUN detection + an admin alert, OUTSIDE the
# sandbox (a stopgap, NOT a preventive guarantee)
# ---------------------------------------------------------------------------
#
# The mechanism here does NOT prevent a second PR — it detects after the fact
# and alerts. The FAR-1264 ``gh`` shim that refuses a second ``gh pr create``
# lives INSIDE the sandbox as an agent-writable claim file: it handles the
# observed failure mode (an accidental re-run of the PR step) but cannot be
# made tamper-proof, so it stays as defence in depth, bounded. A preventive,
# platform-mediated PR-create path is the outstanding design work (XL); until
# it exists, a terminal write re-scans the run's platform-CAPTURED delivery
# evidence for distinct GitHub pull-request URLs and records a breach loudly
# (error log + an admin-scoped in-app notification written inside a SAVEPOINT
# of the SAME transaction as the terminal status, so a failed alert can never
# poison that transaction).
#
# SCOPED TO THE RUN'S OWN DECLARED CONTRACT: the scan runs ONLY when the run's
# frozen pipeline snapshot declares the FAR-1273 ``single_pr_per_run`` node
# flag. Multi-PR-by-design pipelines (e.g. a batch ticket-to-PR pipeline that
# prints one PR URL per ticket) never declare the flag and stay silent, as do
# runs whose snapshot cannot be read (fail-safe: a read failure is a missed
# DETECTION, never a false alert).
#
# Why the captured stdout and NOT the delivery sentinel: FAR-1254's second
# ``gh pr create`` did NOT re-echo the sentinel, so counting sentinel lines —
# or reading the boolean ``delivery_done`` stamp — cannot see a second PR.
# ``gh pr create`` DOES print the URL it created, and that stdout is persisted
# by the engine as telemetry ``agent_stdout`` / ``agent_stderr`` /
# ``sandbox_log_tail`` and, on the retention branches, marker ``raw_output`` —
# text captured by the platform, which the agent cannot retro-edit the way it
# controls its own ``output.json`` ``pr_url`` field. The scan therefore reads
# EVERY string in the three stored blobs (captured output AND declared fields)
# rather than the single first-match the classifier's ``pr_url`` extractor
# keeps, which would collapse both PRs onto one URL.

#: GitHub PR URL grammar for the one-PR-per-run scan (FAR-1274). Mirrors
#: ``pipeline_engine.node_runner._PR_URL_PATTERN`` so the detector and the
#: raw-output ``pr_url`` extractor agree on what counts as a PR URL — copies
#: are the same deliberate layering trade-off recorded for the
#: idempotency-ref regex above (``farna.db`` may not import ``farna.core``:
#: import-linter contract ``db-does-not-import-core``). A shared constant is
#: not reachable from every consumer (``sandbox_policy`` must also stay
#: dependency-free), so every copy — pattern AND flags — is pinned by
#: ``tests/unit/db/test_pr_url_regex_pins.py`` (FAR-1402) instead.
#:
#: Case-INSENSITIVE — the ONE deliberate flag divergence from the extractor
#: copy, and it belongs to THIS copy (FAR-1402). The flag-relevant literals
#: (``https``/``github``/``pull``) are always lowercase in what the PLATFORM
#: itself emits, so the extractor's case-sensitive search never misses a
#: ``gh`` echo; this scan, by contrast, sweeps AGENT-TEXT evidence
#: (summaries, declared ``pr_url`` fields) where the same PR URL appears
#: spelled ``HTTPS://GITHUB.COM/...`` — a case-sensitive harvest would drop
#: that sighting and report one PR where two were delivered (the false
#: negative ``test_case_variant_second_pr_url_still_breaches`` exists to
#: catch). Over-matching is safe for THIS copy only because every hit
#: collapses onto one key in :func:`_normalise_pr_url` before dedup, so a
#: case variant of the SAME PR can never double-count into a false breach.
#: The extractor copy must NOT gain the flag: it persists its first
#: ``search()`` match verbatim as the marker's canonical ``pr_url``, so a
#: case-variant agent-prose mention would otherwise win ahead of ``gh``'s
#: lowercase echo and be recorded as THE delivery URL.
# The exact grammar is pinned against the runtime extractor and sandbox policy;
# retain ``\d`` in the class because those copies are an intentional contract.
_PR_URL_PATTERN = re.compile(
    # The exact grammar is pinned by test_pr_url_regex_pins.py and must match
    # the other copies.  # NOSONAR S5869 — intentional duplicate-safe grammar.
    r"https?://github\.com/[A-Za-z\d_.-]+/[A-Za-z\d_.-]+/pull/\d+",  # NOSONAR S5869
    re.IGNORECASE,
)

#: A line carrying a JSON ``"url":`` key is a ``gh pr list --json ...,url``
#: LISTING of pre-existing open PRs (the delivery prompt's own pre-check),
#: not this run's ``gh pr create`` echo — URL matches on such a line are
#: skipped so listing other open PRs' URLs never reads as a second PR created
#: by this run. Known residual (bounded): a listing flattened to one bare URL
#: per line (``gh pr list --jq``) still counts.
_PR_URL_LISTING_KEY = re.compile(r'"url"\s*:')

#: Bounded walk depth when unwrapping the stored blobs looking for PR URLs
#: (the envelopes nest ~5 deep: artifacts -> output -> output_json -> field).
#: Self-referential blobs terminate via the seen-id set, never a RecursionError.
_PR_SCAN_MAX_DEPTH = 8

#: Hard ceiling on distinct PR URLs the walk collects — bounds both the walk's
#: work and the alert's payload so a pathological/evidence-flood blob can
#: never write a multi-megabyte notification ``body`` or ERROR log line.
_PR_SCAN_MAX_URLS = 50

#: How many URLs the alert body/log actually render; the rest becomes an
#: "(and N more)" suffix (see :func:`format_pr_url_list`).
_MAX_PR_URLS_REPORTED = 10

#: Bounded depth when searching a snapshot node for the flag (top-level, or
#: nested under a policy/config object — the scan tolerates either shape).
_SINGLE_PR_FLAG_SCAN_DEPTH = 4

#: The FAR-1273 node flag that arms the one-PR-per-run contract. Detection
#: (FAR-1274) runs only for runs whose frozen snapshot declares it; pipelines
#: that do not declare it (multi-PR-by-design) are silent.
SINGLE_PR_PER_RUN_FLAG = "single_pr_per_run"

#: Notification category for a one-PR-per-run breach (FAR-1274).
NOTIFICATION_CATEGORY_DUPLICATE_PR = "run.duplicate_pr_delivery"

#: How long the breach alert stays visible before it expires.
_DUPLICATE_PR_NOTIFICATION_TTL = timedelta(days=7)


def _normalise_pr_url(url: str) -> str:
    """Dedup key for one PR URL: scheme-insensitive, host+path lowercased.

    Variants of the SAME PR (``http://`` vs ``https://``, ``GitHub.com`` vs
    ``github.com``, a stray trailing ``.``/``)``) collapse onto one key so a
    single PR can never count twice and manufacture a false breach. The
    original (first-seen) spelling is what gets reported.
    """
    key = url.strip().rstrip(".,;:!?)]}\"'")
    key = re.sub(r"^https?://", "", key, flags=re.IGNORECASE)
    return key.lower()


def _collect_line_pr_urls(line: str, urls: list[str], seen_urls: set[str]) -> bool:
    """Harvest distinct PR URLs from one text line; True once the ceiling is hit.

    A ``gh pr list --json`` listing line is skipped wholesale; surviving matches
    are deduplicated on :func:`_normalise_pr_url`. Returns True when
    *_PR_SCAN_MAX_URLS* was reached so the caller can stop.
    """
    if _PR_URL_LISTING_KEY.search(line):
        return False
    for match in _PR_URL_PATTERN.findall(line):
        key = _normalise_pr_url(match)
        if key in seen_urls:
            continue
        seen_urls.add(key)
        urls.append(match)
        if len(seen_urls) >= _PR_SCAN_MAX_URLS:
            return True
    return False


def _scan_text_pr_urls(text: str, urls: list[str], seen_urls: set[str]) -> None:
    """Line-by-line PR-URL harvest over one string leaf of the value tree."""
    for line in text.splitlines():
        if _collect_line_pr_urls(line, urls, seen_urls):
            return


def _walk_child_items(
    items: Iterable[Any],
    depth: int,
    seen: set[int],
    urls: list[str],
    seen_urls: set[str],
) -> None:
    """Recurse into each child of a dict/list/tuple container."""
    for item in items:
        _walk_pr_urls(item, depth + 1, seen, urls, seen_urls)


def _walk_pr_urls(value: Any, depth: int, seen: set[int], urls: list[str], seen_urls: set[str]) -> None:
    """Collect distinct GitHub PR URLs from every string in the *value* tree.

    Bounded three ways: *_PR_SCAN_MAX_DEPTH* on nesting, the seen-id set for
    cycles (self-referential blobs terminate, never a RecursionError), and
    *_PR_SCAN_MAX_URLS* on the number of distinct URLs collected (the walk
    stops as soon as the ceiling is hit). Strings are matched line-by-line
    with :data:`_PR_URL_PATTERN`; lines that are a ``gh pr list --json``
    listing (see :data:`_PR_URL_LISTING_KEY`) are skipped, and matches are
    deduplicated on :func:`_normalise_pr_url`. Non-string scalars are ignored.
    """
    if depth > _PR_SCAN_MAX_DEPTH or len(seen_urls) >= _PR_SCAN_MAX_URLS:
        return
    if isinstance(value, str):
        _scan_text_pr_urls(value, urls, seen_urls)
        return
    if isinstance(value, (dict, list, tuple)):
        if id(value) in seen:
            return
        seen.add(id(value))
        _walk_child_items(value.values() if isinstance(value, dict) else value, depth, seen, urls, seen_urls)


def collect_delivery_pr_urls(
    outputs: Any,
    telemetry: Any,
    markers: Any,
) -> list[str]:
    """Every distinct GitHub PR URL across the run's delivery evidence (FAR-1274).

    Scans the three blobs the platform persists for a run — the node returns
    (``outputs``), the per-node telemetry (``agent_stdout`` and friends, the
    platform-captured transcript), and the FAR-188 raw-output retention
    markers (``raw_output`` + the declared ``pr_url``) — for PR URLs, in
    first-seen order and deduplicated on the normalised key (variants of one
    PR never count twice). A URL the agent only DECLARED (its ``output.json``
    ``pr_url``) counts too, so evidence survives even when the transcript was
    truncated away. Bounded: at most *_PR_SCAN_MAX_URLS* distinct URLs are
    returned (the alert truncates further for display —
    :func:`format_pr_url_list`).

    Pure and DB-free: unit-testable without a database.
    """
    urls: list[str] = []
    seen_urls: set[str] = set()
    seen_ids: set[int] = set()
    for blob in (outputs, telemetry, markers):
        _walk_pr_urls(blob, 0, seen_ids, urls, seen_urls)
    return urls


def find_duplicate_pr_urls(
    outputs: Any,
    telemetry: Any,
    markers: Any,
) -> list[str]:
    """The one-PR-per-run breach verdict: two-or-more distinct PR URLs, else ``[]``.

    ``[]`` is both "no PR at all" and "exactly one PR" — only a MULTI-PR result
    is a breach (a run referencing the same URL from output + marker + declared
    field is still one PR).
    """
    urls = collect_delivery_pr_urls(outputs, telemetry, markers)
    return urls if len(urls) >= 2 else []


def format_pr_url_list(pr_urls: list[str]) -> str:
    """Render at most *_MAX_PR_URLS_REPORTED* URLs, then "… (and N more)".

    Bounds the alert ``body`` and the ERROR log line: the raw collector allows
    up to *_PR_SCAN_MAX_URLS* URLs, but only the first ten are ever rendered.
    """
    shown = pr_urls[:_MAX_PR_URLS_REPORTED]
    rendered = ", ".join(shown)
    remaining = len(pr_urls) - len(shown)
    if remaining > 0:
        rendered = f"{rendered} (and {remaining} more)"
    return rendered


async def _record_duplicate_pr_notification(session: AsyncSession, run: Run, pr_urls: list[str]) -> None:
    """Write the loud, durable breach alert (FAR-1274) — admin, error level.

    Created through the db-layer ``create_notification`` (NOT the core
    ``Notifier``) for two reasons: the terminalization chokepoint lives here in
    ``farna.db`` and the import-linter contract forbids ``farna.db`` importing
    ``farna.core``; and creating the row in the CALLER'S transaction makes the
    alert atomic with the terminal status write — a rolled-back terminalization
    can never leave a phantom alert behind (the Notifier opens its own session).
    The caller (:func:`_enforce_one_pr_per_run`) runs this inside a SAVEPOINT,
    so a DB-level failure of the SELECT or the INSERT rolls back only the alert
    path — never the caller's terminal status transaction.

    The URL list rendered into ``body`` is truncated by
    :func:`format_pr_url_list` so the body stays bounded regardless of how many
    URLs the collector returned.

    Idempotent per run: a re-terminalization (retry policy re-runs the run)
    finds the earlier alert by ``(org, category, action_url)`` and does not
    stack a second one.
    """
    org_id = getattr(run, "organisation_id", None)
    if org_id is None:
        _log.error(
            "delivery_contract.duplicate_pr_missing_org run=%s pr_urls=%s",
            run.id,
            format_pr_url_list(pr_urls),
        )
        return
    action_url = f"/runs/{run.id}"
    existing = await session.execute(
        select(Notification.id)
        .where(
            Notification.organisation_id == org_id,
            Notification.category == NOTIFICATION_CATEGORY_DUPLICATE_PR,
            Notification.action_url == action_url,
        )
        .limit(1)
    )
    if existing.scalar_one_or_none() is not None:
        return
    run_number = getattr(run, "run_number", None)
    label = f"run #{run_number}" if isinstance(run_number, int) else f"run {run.id}"
    await create_notification(
        session,
        org_id=org_id,
        scope="admin",
        level="error",
        category=NOTIFICATION_CATEGORY_DUPLICATE_PR,
        title=f"Multiple PRs detected in one run — {label}",
        body=(
            f"The one-PR-per-run delivery contract was breached: {label} captured "
            f"{len(pr_urls)} distinct pull-request URLs in its delivery evidence: "
            f"{format_pr_url_list(pr_urls)}. Detection is platform-side (FAR-1274); "
            "the in-sandbox gh guard is defence in depth, bounded. Review the run "
            "and close the duplicate pull request(s)."
        ),
        action_url=action_url,
        dismiss_strategy="org_admin",
        dismissible_at_scope=True,
        expires_at=datetime.now(UTC) + _DUPLICATE_PR_NOTIFICATION_TTL,
    )


def graph_declares_single_pr_per_run(graph_json: Any) -> bool:
    """Whether a snapshot graph declares the FAR-1273 ``single_pr_per_run`` flag.

    Fail-safe: ``None``, non-dicts, or a missing ``nodes`` list return
    ``False`` — the detector stays SILENT rather than risking a false alert on
    a pipeline whose contract it does not know. Only the top-level ``nodes``
    list is walked (snapshots are expanded at creation, the same rule
    :func:`_graph_contains_sandbox_agent` relies on), and each node is
    searched a few levels deep so the flag is found whether it sits at the
    node's top level or nested under a policy/config object.
    """
    if not isinstance(graph_json, dict):
        return False
    nodes = graph_json.get("nodes")
    if not isinstance(nodes, list):
        return False
    return any(_node_declares_single_pr_flag(node, 0) for node in nodes)


def _node_declares_single_pr_flag(value: Any, depth: int) -> bool:
    """Bounded, cycle-tolerant search for ``single_pr_per_run is True``."""
    if depth > _SINGLE_PR_FLAG_SCAN_DEPTH:
        return False
    if isinstance(value, dict):
        if value.get(SINGLE_PR_PER_RUN_FLAG) is True:
            return True
        return any(_node_declares_single_pr_flag(item, depth + 1) for item in value.values())
    if isinstance(value, (list, tuple)):
        return any(_node_declares_single_pr_flag(item, depth + 1) for item in value)
    return False


async def _run_declares_single_pr_per_run(session: AsyncSession, run: Run) -> bool:
    """Read the run's FROZEN snapshot graph and check the FAR-1273 flag.

    The run reads its snapshot (``run.snapshot_id``), never the live pipeline —
    the same rule every other run-scoped behaviour follows. A missing or
    unreadable snapshot returns ``False`` (fail-safe: no alert, no exception).
    """
    snapshot_id = getattr(run, "snapshot_id", None)
    if snapshot_id is None:
        return False
    result = await session.execute(select(PipelineSnapshot.graph_json).where(PipelineSnapshot.id == snapshot_id))
    return graph_declares_single_pr_per_run(result.scalar_one_or_none())


async def _enforce_one_pr_per_run(session: AsyncSession, run: Run) -> None:
    """FAR-1274: detect >1 distinct PR URL in the evidence and alert LOUDLY.

    **Scope.** Runs only when the run's frozen snapshot declares the FAR-1273
    ``single_pr_per_run`` node flag; every other pipeline (multi-PR-by-design
    batch deliverers, prompt-to-PR-style flows that merely LIST other open PRs)
    is silent, and an unreadable snapshot fails safe to silence. For an armed
    run, one indexed snapshot SELECT gates the path — unarmed runs never read
    the blobs at all.

    **Transaction safety (SAVEPOINT).** The whole body — snapshot read, blob
    read, idempotency SELECT and alert INSERT — sits inside
    ``session.begin_nested()``. A bare ``try/except`` cannot un-poison a
    Postgres transaction: a DB-level error there aborts it, and the caller's
    commit would roll back the ALREADY-FLUSHED terminal status (a stuck run,
    silently). The savepoint rolls back only the alert path; the terminal
    write keeps its transaction. Best-effort and NEVER raises (cancellation
    excepted): detection must never wedge or roll back a terminal status
    write.

    **Cost.** The regex walk is pure CPU and runs off the event loop via
    ``asyncio.to_thread`` (the same treatment ``classify`` gives its compute),
    and collection/display are bounded (``_PR_SCAN_MAX_URLS`` /
    ``_MAX_PR_URLS_REPORTED``) so neither the loop nor the alert payload can
    blow up on a fat transcript. Re-reading the blobs the classifier also read
    in this transaction was rejected as out of scope here (it requires
    changing ``classify.py``'s signature); the walk offload is the bounded
    alternative.

    A blob read that fails (RLS precheck, DB blip) degrades to a logged miss —
    the guarantee is detection-of-retained-evidence, so a read failure is a
    gap, not a reason to fail the run.
    """
    try:
        async with session.begin_nested():
            if not await _run_declares_single_pr_per_run(session, run):
                return
            blobs = await read_run_node_outputs_raw(
                session,
                run_id=run.id,
                organisation_id=getattr(run, "organisation_id", None),
            )
            pr_urls = await asyncio.to_thread(
                find_duplicate_pr_urls,
                blobs.outputs,
                blobs.telemetry,
                blobs.markers,
            )
            if not pr_urls:
                return
            _log.error(
                "delivery_contract.duplicate_pr",
                extra={
                    "run_id": str(run.id),
                    "pr_count": len(pr_urls),
                    "pr_urls": format_pr_url_list(pr_urls),
                },
            )
            await _record_duplicate_pr_notification(session, run, pr_urls)
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.exception("delivery_contract.enforcement_failed run=%s", run.id)


def _apply_run_claim_fields(run: Run, status: str, update: _RunStatusUpdate) -> None:
    """Stamp the lifecycle timestamps + claim driven by the new status."""
    if status == "running" and run.started_at is None:
        run.started_at = datetime.now(UTC)
    if update.claimed_by is not None:
        run.claimed_by = update.claimed_by
    if _is_terminal_status(status):
        run.completed_at = datetime.now(UTC)


def _apply_run_error_fields(run: Run, update: _RunStatusUpdate) -> None:
    """Apply the error marker fields (an explicit clear beats a new marker)."""
    if update.clear_error_code:
        # Explicitly clear a prior capacity marker (the error_code=... writes
        # below are conditional on non-None, so None alone cannot clear it).
        run.error_code = None
        run.error_detail = None
    if update.error_code is not None:
        run.error_code = update.error_code
    if update.error_detail is not None:
        run.error_detail = scrub_text_credentials(update.error_detail)


def _apply_run_cost_fields(run: Run, update: _RunStatusUpdate) -> None:
    """Apply the cost fields (sentinel = leave cost_breakdown alone)."""
    if update.total_tokens is not None:
        run.total_tokens = update.total_tokens
    if update.total_cost_usd is not None:
        run.total_cost_usd = update.total_cost_usd
    if update.cost_breakdown is not _COST_BREAKDOWN_SENTINEL:
        # The check_failed direct write PRESERVES the terminal field set: it
        # sets status + completed_at and leaves the cost fields untouched (the
        # check pipeline never passes the cost kwargs). Passing the sentinel
        # (the default) means "leave cost_breakdown alone"; passing None writes
        # an explicit NULL (the pre-component-read terminal transition).
        run.cost_breakdown = update.cost_breakdown


def _apply_run_output_fields(run: Run, update: _RunStatusUpdate) -> None:
    """Apply the token-usage payload.

    FAR-583 B2c: the outputs/telemetry payloads have NO whole-run storage on
    ``runs`` (B1 cut the ORM mapping; the drop migration 0215 removed the
    follow-up PR - the incoming dicts are persisted on
    ``run_node_outputs`` by the primary repo write the caller performs right
    after (:func:`write_run_outputs_from_run`).
    """
    if update.node_token_usage is not None:
        run.node_token_usage = update.node_token_usage


# ---------------------------------------------------------------------------
# FAR-583 run-node-outputs primary-write chokepoint support (B1 contract cut)
# ---------------------------------------------------------------------------

# Retryable SQLSTATEs for the ONE bounded in-session retry of the new-table
# leg (qa iteration-1 correction): ONLY the statement timeout (57014) is
# genuinely savepoint-recoverable — the transaction-aborting states (40001
# serialization failure, 40P01 deadlock, 53300 connection exhaustion) abort
# the WHOLE transaction on Postgres, so re-entering a savepoint after catching
# them fails with 25P02 (a doomed extra round-trip); they go STRAIGHT to
# DualWriteError (the caller's full rollback + orchestration is the correct
# recovery for them). Hard errors (42501 RLS, 23503 FK, 23505 unique) also
# fail immediately. qa iteration 2: hoisted to the shared leaf
# :mod:`farna.db.sqlstates` (the node-runner marker classification consumes
# the same vocabulary module); imported, never forked.
_DUAL_WRITE_RETRYABLE_SQLSTATES = DUAL_WRITE_RETRYABLE_SQLSTATES

# qa iteration 2 (Major 2): the SQLSTATE extractor lives in the shared leaf
# :mod:`farna.db.sqlstates` — the bounded ``__context__`` walk is what keeps
# a savepoint's 25P02 rollback-wrapper failure from masking the ORIGINAL
# error's SQLSTATE (40P01 etc.) as DualWriteError.sqlstate.
_sqlstate_of = sqlstate_of


def _resolve_store_org(
    session_org: uuid.UUID | None,
    organisation_id: uuid.UUID | None,
    *,
    origin: str,
    run_id: uuid.UUID,
    claim_token: str | None,
) -> uuid.UUID:
    """Resolve the org for the store write, failing loudly on an RLS mismatch.

    qa iteration 1 (Major 1): the org-context precheck failures are wrapped as
    DualWriteError (origin='rls_precheck') so the guardDualWrite-style
    catch/rollback/orchestrate contract covers them exactly like an
    in-savepoint store failure. The OutputsRlsMismatch is chained as
    ``__cause__`` for diagnostics; both orgs are carried in the message.
    """
    if session_org is None:
        raise DualWriteError(
            f"run_node_outputs store write requires a bound RLS organisation context (origin={origin}); wrap the call in an org-bound transaction",
            run_id=run_id,
            organisation_id=organisation_id,
            claim_token=claim_token,
            sqlstate=None,
            origin="rls_precheck",
        ) from OutputsRlsMismatch("run_node_outputs store write requires a bound RLS organisation context; wrap the call in `async with session.begin():` + set_rls_org(session, org)")
    if organisation_id is None:
        return session_org
    if session_org != organisation_id:
        raise DualWriteError(
            f"run_node_outputs org mismatch on run {run_id}: session org {session_org} != row org {organisation_id} (origin={origin})",
            run_id=run_id,
            organisation_id=organisation_id,
            claim_token=claim_token,
            sqlstate=None,
            origin="rls_precheck",
        ) from OutputsRlsMismatch(f"run_node_outputs org mismatch on run {run_id}: session org {session_org} != row org {organisation_id}")
    return organisation_id


def _dual_write_sqlstate(exc: BaseException) -> str | None:
    """The failing statement's SQLSTATE, or None for a non-SQLAlchemy error."""
    return _sqlstate_of(exc) if isinstance(exc, SQLAlchemyError) else None


async def _store_run_outputs_with_retry(
    session: AsyncSession,
    *,
    run_id: uuid.UUID,
    organisation_id: uuid.UUID,
    outputs: dict[str, Any] | None,
    telemetry: dict[str, Any] | None,
    claim_token: str | None,
    origin: str,
    inherited_outputs: dict[str, Any] | None,
    inherited_telemetry: dict[str, Any] | None,
) -> None:
    """ONE bounded in-session retry of the REPLACE store write.

    Only the statement-timeout SQLSTATE is savepoint-recoverable (see
    ``_DUAL_WRITE_RETRYABLE_SQLSTATES``); everything else, and a second
    failure, raises :class:`DualWriteError` with the savepoint rolled back.
    """
    for attempt in (1, 2):
        savepoint = session.begin_nested()
        try:
            async with savepoint:
                await replace_run_node_outputs(
                    session,
                    run_id=run_id,
                    organisation_id=organisation_id,
                    outputs=outputs,
                    telemetry=telemetry,
                    inherited_outputs=inherited_outputs,
                    inherited_telemetry=inherited_telemetry,
                )
            return
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            state = _dual_write_sqlstate(exc)
            if attempt == 1 and state in _DUAL_WRITE_RETRYABLE_SQLSTATES:
                continue
            raise DualWriteError(
                f"run_node_outputs store write failed (origin={origin}, sqlstate={state}): {exc}",
                run_id=run_id,
                organisation_id=organisation_id,
                claim_token=claim_token,
                sqlstate=state,
                origin=origin,
            ) from exc


async def write_run_outputs_from_run(
    session: AsyncSession,
    *,
    run_id: uuid.UUID,
    organisation_id: uuid.UUID | None,
    outputs: dict[str, Any] | None,
    telemetry: dict[str, Any] | None,
    claim_token: str | None = None,
    origin: str = "update_run_status",
    inherited_outputs: dict[str, Any] | None = None,
    inherited_telemetry: dict[str, Any] | None = None,
) -> None:
    """The PRIMARY repo store write of a run's outputs/telemetry blobs.

    B1 contract cut (FAR-583): this is not a dual-write. And B2c the writers
    no longer touch the ``runs`` blob columns at all (their SET clauses are
    absent from the fenced UPDATE as well; the DB columns were removed by
    the drop migration 0215) - the
    ``run_node_outputs`` REPLACE write
    (:func:`replace_run_node_outputs` - upsert ``__final__``/metadata rows
    + delete-absent ordered AFTER upserts, metadata flags re-derived) inside
    a SAVEPOINT in the caller's transaction is the ONLY store, and it FAILS
    LOUDLY when it fails. The pre-B1 name was
    ``dual_write_run_node_outputs``; renamed to reflect primacy.

    FAR-583-ERA semantics that survive the cut:

    * ``inherited_outputs`` / ``inherited_telemetry`` still carry the
      caller-captured PRE-WRITE stored dicts (qa M19 - read from the
      CURRENT new-table state since B2c) so inherited ``__``-prefixed
      keys are filtered from the store write instead of raising (their
      rows SURVIVE the REPLACE).
    * On store failure: ONE bounded in-session retry for the retryable
      SQLSTATEs (statement timeout only — see
      ``_DUAL_WRITE_RETRYABLE_SQLSTATES``); a transaction-aborting or hard
      error (or a second failure) raises :class:`DualWriteError` with the
      savepoint rolled back — the caller's transaction is left
      intact-but-poisoned so ITS rollback completes and the run is never
      half-written (the core-side orchestrator terminalizes the run and
      re-raises past the caller's transaction).
    * The former org-less silent skip is GONE: with the store the only
      holder of the payloads, a silently skipped store write would be data loss. An
      ORG-CONTEXT failure raises :class:`DualWriteError` too (qa iteration 1
      Major 1): a session with NO RLS org context or a MISMATCHED one is
      wrapped as ``DualWriteError(..., origin='rls_precheck')`` (carrying both
      orgs in the message) so every chokepoint failure shape flows through the
      SAME catch/rollback/orchestrate contract — an un-orchestrated
      ``OutputsRlsMismatch`` escape (no terminalize, no event) would violate
      the guard obligation below. The raw
      :class:`OutputsRlsMismatch` is chained as ``__cause__`` for diagnostics.
    * The kill-switch is GONE (removed with its machinery at B2a): there is
      no emergency OFF for this write - a failure surfaces through the
      loud abort alone.
    """
    if outputs is None and telemetry is None:
        return

    session_org = await read_rls_org(session)
    organisation_id = _resolve_store_org(
        session_org,
        organisation_id,
        origin=origin,
        run_id=run_id,
        claim_token=claim_token,
    )
    await _store_run_outputs_with_retry(
        session,
        run_id=run_id,
        organisation_id=organisation_id,
        outputs=outputs,
        telemetry=telemetry,
        claim_token=claim_token,
        origin=origin,
        inherited_outputs=inherited_outputs,
        inherited_telemetry=inherited_telemetry,
    )


class UpdateRunStatusOptions(TypedDict, total=False):
    """Keyword-only options accepted by :func:`update_run_status` (python:S107).

    Grouped behind ``**options: Unpack[UpdateRunStatusOptions]`` so the function
    stays inside the S107 parameter budget without changing a single caller:
    every option keeps its exact name, type and default, and mypy still
    type-checks each keyword at the call site. ``total=False`` models the
    defaults; the body applies them via ``options.get(name, default)``.
    """

    error_code: str | None
    error_detail: str | None
    total_tokens: int | None
    total_cost_usd: Decimal | None
    cost_breakdown: Any
    node_token_usage: dict[str, Any] | None
    outputs_json: dict[str, Any] | None
    node_telemetry_json: dict[str, Any] | None
    claimed_by: str | None
    clear_error_code: bool
    claim_token: str | None
    from_status: str | None
    not_status: str | None
    refund_claim_count: bool


async def update_run_status(
    session: AsyncSession,
    run_id: uuid.UUID,
    status: str,
    **options: Unpack[UpdateRunStatusOptions],
) -> Run | None:
    """Write a run's status (optionally + blobs) — the FAR-583 store-write
    chokepoint.

    When *outputs_json* / *node_telemetry_json* are passed (the blobs kwargs
    keep their historical names for API stability), the payloads are persisted
    on ``run_node_outputs`` INSIDE THIS transaction by the primary repo write
    (:func:`write_run_outputs_from_run` — B1 contract cut: the legacy ``runs``
    blob columns are no longer written and their ORM mapping is gone) — which
    makes this function raise
    :class:`~farna.db.crud.run_node_outputs.DualWriteError` when the
    store leg fails (qa M16 guard obligation): the caller's transaction
    must be rolled back cleanly (fail-closed abort) and the run terminalized
    ``dual_write_failed`` by the core orchestrator.

    GUARD OBLIGATION — every blobs-passing call site MUST wrap the call in
    :func:`farna.core.run_outputs_dualwrite.guard_dual_write` (catch →
    rollback → orchestrate → re-raise). The sanctioned wrapped sites:

    * ``core.cost_controller.finalize._write_finalized_run`` (the single
      finalization write);
    * ``core.cost_controller.finalize._fallback_write`` (the legacy fallback
      branch);
    * ``core.cost_controller.finalize._reduced_escape`` (the reduced escape —
      blobs arrive via ``**finalize_fields``).

    Sites passing NO blobs (``core.dispatch._org_capacity_deferred``,
    ``core.pipeline_execution.defer_capacity_denied_run_to_awaiting_human``,
    the ``executor`` claim/capacity/ceiling writes, ``api.routes.hitl.claim_gate``,
    ``finalize._write_empty_terminal``) cannot raise DualWriteError and need
    no guard. A new blobs-passing call site added without the guard aborts
    un-orchestrated (no terminalize, no event) — the
    ``test_run_outputs_gate`` architecture pin fails it.

    LOCK BOUND — placed at the CALLER, deliberately (FAR-1601): both of this
    function's row-locking statements (the unfenced ``SELECT ... FOR
    UPDATE`` and ``_UPDATE_STATUS_FENCED_SQL``) wait on the hot ``runs``
    row, and this is SHARED CRUD. Bounding them HERE would inject a 55P03
    failure into every caller — including the many that wrap this call in a
    broad ``except Exception``, which would swallow it into a SILENT lost
    write (the exact failure mode the bound exists to prevent). Only the
    caller knows what a 55P03 means for its own recovery, so the caller
    issues ``db.crud.row_lock.set_mutation_row_lock_timeout(session)`` at the
    TOP of its transaction, before any lock (FAR-1584 / FAR-1592 pattern).
    FAR-1610 (commit ``310f9e48e``) issued the bound at the hot ``runs``
    writers — the dispatch-admission transaction (``core.dispatch``) and the
    executor's run-status / claim / capacity / ceiling paths — closing the
    caller-side follow-up this note originally recorded under FAR-1601.
    Bounding here remains deliberately out of scope for this shared function.
    """
    _reject_unknown_options(options, _RUN_STATUS_UPDATE_OPTION_DEFAULTS, "update_run_status")
    resolved_options: dict[str, Any] = {name: options.get(name, default) for name, default in _RUN_STATUS_UPDATE_OPTION_DEFAULTS.items()}
    update = _RunStatusUpdate(**resolved_options)
    # FAR-3057 write boundary: every taxonomy failure code is stored as its
    # canonical dotted code (a raw exception class name resolves through the
    # shared fallback and is retained in error_detail). Status-named terminal
    # markers without a dotted taxonomy entry (budget_exceeded, cost/spend
    # ceiling reasons, dual_write_failed) pass through unchanged, and the
    # capacity markers are scheduling state consumed verbatim by the
    # reconciliation predicates.
    if update.error_code is not None and update.error_code not in CAPACITY_MARKERS:
        update.error_code, update.error_detail = _canonicalize_error_for_write(update.error_code, update.error_detail)
    if status not in RUN_STATUS_WHITELIST:
        raise ValueError(f"invalid run status: {status!r}")
    if update.refund_claim_count and update.claim_token is None:
        # A refund decrements the claim the caller is refunding, so it is only
        # meaningful fenced to that claim's token. Refusing here prevents a
        # silent no-op (the ORM path has no token to fence against) — the same
        # fail-loud contract as the fence helpers.
        raise ValueError("refund_claim_count requires claim_token (refund is fenced to the claim it refunds)")
    if update.claim_token is not None:
        return await _update_run_status_fenced(session, run_id, status, update=update)
    return await _update_run_status_orm(session, run_id, status, update=update)


async def _update_run_status_orm(
    session: AsyncSession,
    run_id: uuid.UUID,
    status: str,
    *,
    update: _RunStatusUpdate,
) -> Run | None:
    """The unfenced ORM write path: row lock, field stamping, store write.

    The ``SELECT ... FOR UPDATE`` row lock is what serializes the read-then-write
    so the *not_status* guard is evaluated against the authoritative row state.
    """
    result = await session.execute(select(Run).where(Run.id == run_id).with_for_update())
    run = result.scalar_one_or_none()
    if run is None:
        return None
    # Guarded write (qa F7): when *not_status* is set and the row is currently
    # in that status, the write is SKIPPED (logged) instead of applied. The
    # read-then-write here is serialized by the FOR UPDATE row lock, so the
    # guard is evaluated against the authoritative row state — a concurrent
    # writer (e.g. the park sweep parking the run mid-claim) either committed
    # before this lock was taken (guard sees it) or waits behind it.
    if update.not_status is not None and run.status == update.not_status:
        _log.info(
            "run_status.guard_skipped run=%s requested=%s forbidden_from=%s — write not applied",
            run.id,
            status,
            update.not_status,
        )
        return run
    run.status = status
    # FAR-583 qa-M19 (B2c): capture the PRE-WRITE stored blob dicts BEFORE — the primary store write filters inherited
    # ``__``-prefixed keys against exactly these (B1-era legacy rows carry
    # sentinels on the legacy column; the drop migration 0215's repair
    # re-maps them into the new table — they never reach the new-table
    # capture) so an
    # inherited sentinel id can never wedge the run's terminalization.
    # B2c: the capture reads the CURRENT new-table state via the repo reader — one extra SELECT, only when the
    # payload actually carries blobs (same shape as the fenced branch).
    pre_write_outputs: Any = None
    pre_write_telemetry: Any = None
    if update.outputs_json is not None or update.node_telemetry_json is not None:
        # getattr mirrors the store write below (a fake Run stand-in in unit
        # tests carries no organisation_id; an org-less capture reads across
        # the row set the reader's tenant compensation covers).
        # B2c: the capture reads the CURRENT new-table state (readers are
        # new-table-only; the runs blob columns are unwritten since B1 and
        # were dropped by migration 0215; the inherited-sentinel filter
        # speaks new-table
        # row ids now).
        stored = await read_run_node_outputs_raw(session, run_id=run_id, organisation_id=getattr(run, "organisation_id", None))
        pre_write_outputs = stored.outputs
        pre_write_telemetry = stored.telemetry
    _apply_run_claim_fields(run, status, update)
    _apply_run_error_fields(run, update)
    _apply_run_cost_fields(run, update)
    _apply_run_output_fields(run, update)
    await session.flush()
    # FAR-583 B1 primary write: when the payload carries outputs/telemetry the
    # run_node_outputs REPLACE leg is the ONLY store (fail-loud). A failure
    # raises DualWriteError — the caller's rollback completes cleanly and the
    # core orchestrator terminalizes the run (fail-closed abort).
    await write_run_outputs_from_run(
        session,
        run_id=run_id,
        # getattr: a fake Run stand-in (unit tests) carries no organisation_id;
        # the helper resolves it from the session's RLS org (raises
        # fail-closed when the session has none — the org-less skip is gone).
        organisation_id=getattr(run, "organisation_id", None),
        outputs=update.outputs_json,
        telemetry=update.node_telemetry_json,
        claim_token=update.claim_token,
        origin="update_run_status.orm",
        inherited_outputs=pre_write_outputs if isinstance(pre_write_outputs, dict) else None,
        inherited_telemetry=pre_write_telemetry if isinstance(pre_write_telemetry, dict) else None,
    )
    if run.status in TERMINAL_STATUSES:
        await _classify_terminal_run(session, run)
    return run


_UPDATE_STATUS_FENCED_SQL = text(
    "UPDATE runs SET "  # nosec B608  # noqa: S608 - interpolates the lifecycle's own status literals only (never caller data)
    "status = CASE "
    "  WHEN cancellation_requested AND :status IN ('awaiting_human', 'complete') THEN 'cancelled' "
    "  ELSE :status END, "
    "started_at = CASE WHEN :status = 'running' AND started_at IS NULL THEN now() ELSE started_at END, "
    "completed_at = CASE "
    "  WHEN cancellation_requested AND :status IN ('awaiting_human', 'complete') THEN now() "
    "  WHEN :status IN (" + STORAGE_TERMINAL_STATUS_SQL + ") THEN now() "
    "  ELSE completed_at END, "
    "claimed_by = CASE WHEN CAST(:claimed_by AS text) IS NOT NULL THEN CAST(:claimed_by AS text) ELSE claimed_by END, "
    "error_code = CASE WHEN :clear_error_code THEN NULL "
    "  ELSE COALESCE(CAST(:error_code AS text), error_code) END, "
    "error_detail = CASE WHEN :clear_error_code THEN NULL "
    "  WHEN CAST(:error_code AS text) IS NOT NULL THEN CAST(:error_detail AS text) ELSE error_detail END, "
    "total_tokens = COALESCE(:total_tokens, total_tokens), "
    "total_cost_usd = COALESCE(:total_cost_usd, total_cost_usd), "
    "cost_breakdown = CASE WHEN :cost_breakdown_sentinel THEN CAST(cost_breakdown AS jsonb) "
    "  ELSE CAST(:cost_breakdown AS jsonb) END, "
    "node_token_usage = CASE WHEN CAST(:node_token_usage AS jsonb) IS NOT NULL "
    "  THEN CAST(:node_token_usage AS jsonb) ELSE CAST(node_token_usage AS jsonb) END, "
    "claim_count = CASE WHEN :refund_claim_count "
    "  THEN GREATEST(claim_count - 1, 0) ELSE claim_count END "
    "WHERE id=:rid "
    "AND (CAST(:tok AS text) IS NULL OR claim_token = CAST(:tok AS text)) "
    "AND (CAST(:from_status AS text) IS NULL OR status = CAST(:from_status AS text)) "
    "AND (CAST(:not_status AS text) IS NULL OR status <> CAST(:not_status AS text)) "
    "AND (cancellation_requested = false OR :status IN ('cancelled', 'awaiting_human', 'complete')) "
    "RETURNING id"
)


async def _update_run_status_fenced(
    session: AsyncSession,
    run_id: uuid.UUID,
    status: str,
    *,
    update: _RunStatusUpdate,
) -> Run | None:
    """Fenced variant of :func:`update_run_status` (dist/runtime-core A1).

    A single conditional UPDATE guarded by ``claim_token = :tok`` (a superseded
    executor cannot terminalize the run out from under a successor), an optional
    ``status = :from_status`` source-state constraint (used by the capacity
    demotion), and CANCEL-WINS precedence (``cancellation_requested = false``
    unless the write is a ``cancelled`` write). An ``awaiting_human``/``complete``
    write against a cancellation-requested row is rewritten to ``cancelled`` in
    the same statement. Returns the refreshed Run row, or ``None`` when the
    guards rejected the write (superseded / wrong source state /
    cancelled-and-not-a-cancel-write / missing).
    """
    # FAR-583 qa-M19: the PRE-WRITE legacy blob dicts for the fenced branch
    # are captured AFTER the fenced UPDATE (just below, next to the store
    # write, where *refreshed_run* carries the row's organisation_id): the
    # fenced UPDATE's SET clauses never touch the blob stores, so the
    # capture is pre-write-equivalent while still binding the tenant
    # predicate the raw reader compensates with. Only when the payload
    # actually carries blobs — a fenced write without outputs/telemetry never
    # needs the pre-state.
    result = await session.execute(
        _UPDATE_STATUS_FENCED_SQL,
        {
            "status": to_storage_status(status),
            "rid": str(run_id),
            "tok": update.claim_token,
            "from_status": to_storage_status(update.from_status),
            "not_status": to_storage_status(update.not_status),
            "error_code": update.error_code,
            "error_detail": scrub_text_credentials(update.error_detail),
            "total_tokens": update.total_tokens,
            "total_cost_usd": update.total_cost_usd,
            "cost_breakdown_sentinel": update.cost_breakdown is _COST_BREAKDOWN_SENTINEL,
            # When the sentinel is used the ELSE branch is never taken, but the
            # parameter still must be bindable (NULL json) — never the sentinel
            # object itself. JSON-typed params are serialized via ``_json_bind``:
            # asyncpg's json codec rejects raw dict/list (DataError), so the
            # fenced terminal write must encode them exactly like the ORM path.
            "cost_breakdown": (None if update.cost_breakdown is _COST_BREAKDOWN_SENTINEL else _json_bind(update.cost_breakdown)),
            "node_token_usage": _json_bind(update.node_token_usage),
            "claimed_by": update.claimed_by,
            "clear_error_code": update.clear_error_code,
            "refund_claim_count": update.refund_claim_count,
        },
    )
    if result.fetchone() is None:
        return None
    # ``populate_existing`` forces a REAL row read rather than returning the
    # session's identity-map object (which is STALE for status/error_code/
    # outputs_json after the raw fenced UPDATE above — finalize_cost loads the
    # run earlier in the same transaction). The classification hook needs the
    # freshly-written facts.
    refreshed = await session.execute(select(Run).where(Run.id == run_id).execution_options(populate_existing=True))
    refreshed_run = refreshed.scalar_one_or_none()
    if refreshed_run is None:
        return None
    # The pre-write capture (FAR-583 qa-M19, B2c): the inherited-key filter
    # compares against the CURRENT new-table state; the tenant predicate
    # binds the row's org.
    pre_write_outputs: Any = None
    pre_write_telemetry: Any = None
    if update.outputs_json is not None or update.node_telemetry_json is not None:
        # B2c: the capture reads the CURRENT new-table state (see the ORM
        # branch comment).
        stored = await read_run_node_outputs_raw(session, run_id=run_id, organisation_id=refreshed_run.organisation_id)
        pre_write_outputs = stored.outputs
        pre_write_telemetry = stored.telemetry
    # FAR-583 B1 primary write: fenced branch — the REPLACE leg runs ONLY when
    # the fence accepted the write (rowcount 1, checked above). The retry +
    # fail-loud contract is the shared helper's; a DualWriteError here rolls
    # back the fenced status write together with the store leg (the run row
    # is never half-written). The legacy blob columns are no longer written.
    await write_run_outputs_from_run(
        session,
        run_id=run_id,
        organisation_id=refreshed_run.organisation_id,
        outputs=update.outputs_json,
        telemetry=update.node_telemetry_json,
        claim_token=update.claim_token,
        origin="update_run_status.fenced",
        inherited_outputs=pre_write_outputs if isinstance(pre_write_outputs, dict) else None,
        inherited_telemetry=pre_write_telemetry if isinstance(pre_write_telemetry, dict) else None,
    )
    if refreshed_run.status in TERMINAL_STATUSES:
        await _classify_terminal_run(session, refreshed_run)
    return refreshed_run


async def unpark_parked_run(session: AsyncSession, *, run_id: uuid.UUID, org_id: uuid.UUID) -> None:
    """Un-park a ``hitl_parked`` run back to ``awaiting_human`` (qa F15).

    The single shared un-park transition (FAR-604 D3): a parked run re-enters
    normal admission the moment its gate is decided — by
    ``HITLManager._decide`` (approve/reject/deliver-manual) or by the gate
    coalescing's supersede close-out (the old gate auto-rejected). The
    predicate is guarded to ``status = 'hitl_parked'`` ONLY, so it is a no-op
    for every non-parked run and can never clobber a concurrent
    running/claimed transition. Parked runs resumed by the dispatcher
    reconcile instead go through ``resume_run`` (which claims the row).

    LOCK BOUND — placed at the CALLER, deliberately (FAR-1601): this guarded
    ``UPDATE`` takes the hot ``runs`` row lock, but it is SHARED CRUD, so the
    bound belongs in the caller's transaction (``set_mutation_row_lock_timeout``
    at the top, before any lock — FAR-1584 / FAR-1592): only a caller can
    decide what a 55P03 failure means for its own flow, and injecting one
    here would surface as a bare exception inside the HITL decide path.
    FAR-1610 (commit ``310f9e48e``) issued the bound at BOTH callers — the
    ``core.hitl_manager`` decide path and
    ``gate_coalescing.evaluate_gate_coalescing`` — closing the caller-side
    follow-up this note originally recorded under FAR-1601.
    """
    # FAR-2705: the source status is NOT a hand-listed literal — it must be an
    # edge the lifecycle table declares into ``awaiting_human``. The guarded
    # UPDATE keeps this writer's narrow "parked only" contract (never a no-op
    # wide transition); the assert makes a missing table edge a load-time-like
    # programming error instead of a silent writer/table drift.
    allowed_from = allowed_from_for_target(AWAITING_HUMAN_STATUS)
    if HITL_PARKED_STATUS not in allowed_from:
        raise ValueError(f"lifecycle table declares no {HITL_PARKED_STATUS!r} -> {AWAITING_HUMAN_STATUS!r} edge")
    await session.execute(
        update(Run)
        .where(
            Run.id == run_id,
            Run.organisation_id == org_id,
            Run.status == HITL_PARKED_STATUS,
        )
        .values(status=AWAITING_HUMAN_STATUS)
    )


_TRANSITION_SQL = text(
    "UPDATE runs SET status=CAST(:target AS text), "  # nosec B608  # noqa: S608 - interpolates the lifecycle's own status literals only (never caller data)
    "completed_at = CASE WHEN CAST(:target AS text) IN (" + STORAGE_TERMINAL_STATUS_SQL + ") "
    "THEN now() ELSE completed_at END, "
    "error_code = COALESCE(CAST(:error_code AS text), error_code), "
    "error_detail = CASE WHEN CAST(:error_code AS text) IS NOT NULL "
    "THEN CAST(:error_detail AS text) ELSE error_detail END "
    "WHERE id=:rid AND organisation_id=:oid "
    "AND status IN :allowed_from "
    "AND (CAST(:tok AS text) IS NULL OR claim_token = CAST(:tok AS text)) "
    "AND cancellation_requested = false "
    "RETURNING id"
).bindparams(bindparam("allowed_from", expanding=True))


async def transition_run(
    session: AsyncSession,
    run_id: uuid.UUID,
    org_id: uuid.UUID,
    *,
    target_status: str,
    error_code: str | None = None,
    error_detail: str | None = None,
    claim_token: str | None = None,
    allowed_from: frozenset[str] | None = None,
) -> bool:
    """The primary fenced run-transition authority (dist/runtime-core A1).

    The single fenced run-transition authority for the REST/executor paths —
    ``saq_hooks._mark_run_failed`` is a deliberate SECOND fenced authority for
    the guarded SAQ task_failure path (PR #1003), so this is the primary, not
    the only, fence.

    Performs ONE conditional ``UPDATE ... WHERE ... RETURNING id`` that is safe
    under concurrency:

    * ``status IN (allowed_from)`` — the transition only applies when the row
      is currently in an admissible source state. When *allowed_from* is omitted
      it is DERIVED from the lifecycle transition table
      (:func:`farna.lifecycle.allowed_from_for_target`): only a source status
      with a declared edge into *target_status* is admissible, so an edge the
      table does not declare can never be taken.
    * ``(:tok IS NULL OR claim_token = :tok)`` — when *claim_token* is given the
      write is FENCED to the claim that owns the run; a superseded executor's
      token no longer matches and the write is a no-op (rowcount 0).
    * ``cancellation_requested = false`` — CANCEL-WINS precedence: once a
      cancellation is requested, no non-cancelled writer can transition the row;
      only the cancel path (which sets ``cancellation_requested``) may write
      ``cancelled``.

    ``completed_at`` is stamped only for terminal targets; ``error_code`` /
    ``error_detail`` are written only when *error_code* is provided (an explicit
    ``None`` never clears a prior marker — callers use the ``clear_error_code``
    path of :func:`update_run_status` for that).

    A provided failure code is canonicalised through the shared write-time
    mapping before the UPDATE (capacity markers pass through).

    Returns ``True`` when exactly one row was transitioned (``RETURNING id``
    yielded a row), ``False`` when the guards rejected the write (superseded /
    wrong source state / cancellation requested / row missing).

    RLS org context must be set by the caller (all ``db.crud.run`` functions
    require it).

    LOCK BOUND — placed at the CALLER, deliberately (FAR-1601): the
    ``_TRANSITION_SQL`` ``UPDATE`` below waits on the hot ``runs`` row lock.
    This is the SHARED fenced transition authority, so the bound is issued in
    the caller's transaction (``set_mutation_row_lock_timeout`` at the top,
    before any lock): bounding it here would make every caller's broad
    ``except Exception`` swallow a 55P03 into a SILENT missed transition —
    worse than the unbounded wait it replaces. FAR-1610 (commit ``310f9e48e``)
    issued the bound at the caller's transaction before this write (the
    ``HITLManager.claim`` path sets it ahead of the claim UPDATE and the
    subsequent ``transition_run``; see ``api.routes.hitl.claim_review``),
    closing the caller-side follow-up this note originally recorded.
    """
    if target_status not in RUN_STATUS_WHITELIST:
        raise ValueError(f"invalid run status: {target_status!r}")
    if error_code is not None and error_code not in CAPACITY_MARKERS:
        error_code, error_detail = _canonicalize_error_for_write(error_code, error_detail)
    if allowed_from is None:
        allowed_from = allowed_from_for_target(target_status)
    result = await session.execute(
        _TRANSITION_SQL,
        {
            "target": to_storage_status(target_status),
            "rid": str(run_id),
            "oid": str(org_id),
            "error_code": error_code,
            "error_detail": scrub_text_credentials(error_detail),
            "tok": claim_token,
            "allowed_from": list(to_storage_statuses(allowed_from)),
        },
    )
    ok = result.fetchone() is not None
    if ok and target_status in TERMINAL_STATUSES:
        refreshed = await session.execute(select(Run).where(Run.id == run_id).execution_options(populate_existing=True))
        refreshed_run = refreshed.scalar_one_or_none()
        if refreshed_run is not None and refreshed_run.status in TERMINAL_STATUSES:
            await _classify_terminal_run(session, refreshed_run)
    return ok


async def request_cancellation(
    session: AsyncSession,
    run_id: uuid.UUID,
    *,
    reason: str = CANCEL_REASON_USER_REQUESTED,
    actor: str | None = None,
) -> Run | None:
    """Flag *run_id* cancellation-requested and terminalise it ``cancelled``.

    FAR-1233: the WHY/WHO are persisted in the SAME write — ``reason`` must be
    one of :data:`~farna.db.models.run.CANCEL_REASON_VALUES` (a closed
    vocabulary the DB also backstops with ``ck_runs_cancel_reason``) and
    ``actor`` is the acting account id, defaulting to
    :data:`~farna.db.models.run.CANCELLED_BY_SYSTEM` when the caller has no
    authenticated account in scope.

    Because ``cancellation_requested`` is written ONLY here, every later
    CANCEL-WINS transition (the fenced UPDATE's cancel branch, the executor's
    claim-time terminalisation, ``finalize._apply_cancel_wins``) lands on a row
    whose ``cancel_reason`` is already recorded.

    LOCK BOUND — placed at the CALLER, deliberately (FAR-1601): the
    ``SELECT ... FOR UPDATE`` below is a REQUEST path — an unbounded wait here
    hangs an API/MCP call until HAProxy culls the session (the FAR-1524 O11
    class). The bound still belongs in the caller's transaction
    (``set_mutation_row_lock_timeout(session)`` at the top, before the lock):
    this is SHARED CRUD, and only the caller can decide whether a 55P03 means
    a visible 409/500 response or a retryable outcome. FAR-1610 (commit
    ``310f9e48e``) issued the bound at BOTH callers —
    ``api.routes.runs._cancel_run`` maps the 55P03 to a visible 409 and
    ``api.mcp_server._cancel_run_impl`` maps it to a branchable ``lock_timeout``
    result — closing the caller-side follow-up this note originally recorded
    under FAR-1601, so an unbounded wait is no longer reachable from these
    paths.
    """
    if reason not in CANCEL_REASON_VALUES:
        raise ValueError(f"invalid cancel reason: {reason!r}")
    result = await session.execute(select(Run).where(Run.id == run_id).with_for_update())
    run = result.scalar_one_or_none()
    if run is None:
        return None
    run.cancellation_requested = True
    run.status = "cancelled"
    run.cancel_reason = reason
    run.cancelled_by = actor or CANCELLED_BY_SYSTEM
    run.completed_at = datetime.now(UTC)
    await session.flush()
    if run.status in TERMINAL_STATUSES:
        await _classify_terminal_run(session, run)
    return run


# Active (non-terminal) run statuses — the canonical set defined ONCE in
# models.run (the never-entered ``waiting_for_lock`` sub-state was excised in
# migration 0074/0075). A pending run only counts when ``include_pending=True``
# is requested (variant-group quota); capacity gates pass
# ``include_pending=False`` because a pending run does not hold a slot.
_ACTIVE_RUN_STATUSES = ACTIVE_RUN_STATUSES


def _active_run_statuses(include_pending: bool) -> set[str]:
    """Resolve the status set for an active-run count (qa F14).

    * ``include_pending=True`` (quota): all non-terminal runs including
      ``pending``.
    * ``include_pending=False``: running/awaiting_human/claimed/unknown/
      hitl_parked — a pending run does not hold capacity. The pipeline gate
      additionally excludes the human-waiting statuses (FAR-604 D1); that
      scoping is selected inside :func:`_count_active_runs` (which already
      knows the gate's scope) instead of a required ``scope`` keyword here —
      the old required kwarg broke every two-argument caller/test.
    """
    if include_pending:
        return set(_ACTIVE_RUN_STATUSES)
    return set(_ACTIVE_RUN_STATUSES - {"pending"})


async def _count_active_runs(
    session: AsyncSession,
    *,
    org_id: uuid.UUID | None,
    pipeline_id: uuid.UUID | None,
    include_pending: bool,
    exclude_run_id: uuid.UUID | None,
) -> int:
    """Shared active-run counter for the pipeline- and org-scoped gates.

    Scopes to exactly one of *org_id* (org gate) or *pipeline_id* (pipeline
    gate). ``include_pending=True`` counts every non-terminal status (quota
    semantics); ``include_pending=False`` selects the capacity set — the
    pipeline gate excludes the human-waiting statuses (FAR-604 D1), the org
    gate does not. Optionally excludes a specific *run_id* so a pending run
    does not count itself when checking capacity.
    """
    # Pipeline scope (include_pending=False only) excludes the human-waiting
    # statuses (FAR-604 D1: a human decision may take days and must never
    # starve admission); the org scope keeps counting them (the org-wide
    # worker pool stays bounded). include_pending=True is the QUOTA semantics
    # and wins over the scope: every non-terminal status counts.
    if include_pending:
        statuses = _active_run_statuses(True)
    elif pipeline_id is not None:
        statuses = set(PIPELINE_CAPACITY_STATUSES)
    else:
        statuses = _active_run_statuses(False)
    stmt = (
        select(func.count())
        .select_from(Run)
        .where(
            Run.status.in_(statuses),
            Run.cancellation_requested.is_(False),
        )
    )
    if pipeline_id is not None:
        stmt = stmt.where(Run.pipeline_id == pipeline_id)
    elif org_id is not None:
        stmt = stmt.where(Run.organisation_id == org_id)
    if exclude_run_id is not None:
        stmt = stmt.where(Run.id != exclude_run_id)
    result = await session.execute(stmt)
    return int(result.scalar_one_or_none() or 0)


async def count_active_runs_for_pipeline(
    session: AsyncSession,
    pipeline_id: uuid.UUID,
    include_pending: bool,
    exclude_run_id: uuid.UUID | None = None,
) -> int:
    """Count active runs for a pipeline.

    ``include_pending`` selects the behaviour (plan F3b — two behaviours
    instead of three):

    * ``include_pending=False`` (capacity gate): counts only runs that are
      actually executing or claimed (running/claimed/unknown) — a pending run
      does not hold capacity, and NEITHER does a run parked on a human
      decision (``awaiting_human``/``hitl_parked`` are excluded — FAR-604 D1:
      a human decision may take days and must never starve the pipeline's
      admission; the 2026-09-04 incident had 20 awaiting_human runs consuming
      a 20-cap pipeline for 26h). The org-level gate still counts those runs.
    * ``include_pending=True`` (variant-group quota): counts all non-terminal
      runs including ``pending``, preserving the 429 quota semantics.

    Optionally excludes a specific *run_id* from the count so a pending run does
    not count itself when checking capacity.
    """
    return await _count_active_runs(
        session,
        org_id=None,
        pipeline_id=pipeline_id,
        include_pending=include_pending,
        exclude_run_id=exclude_run_id,
    )


async def count_active_runs_by_pipeline(
    session: AsyncSession,
    pipeline_ids: Iterable[uuid.UUID],
) -> dict[uuid.UUID, int]:
    ids = sorted(set(pipeline_ids))
    if not ids:
        return {}
    stmt = (
        select(Run.pipeline_id, func.count())
        .select_from(Run)
        .where(
            Run.pipeline_id.in_(ids),
            Run.status.in_(sorted(PIPELINE_CAPACITY_STATUSES)),
            Run.cancellation_requested.is_(False),
        )
        .group_by(Run.pipeline_id)
    )
    result = await session.execute(stmt)
    counts: dict[uuid.UUID, int] = {}
    for pipeline_id, count in result.all():
        counts[pipeline_id] = int(count)
    return counts


async def count_active_runs_for_org(
    session: AsyncSession,
    org_id: uuid.UUID,
    *,
    include_pending: bool,
    exclude_run_id: uuid.UUID | None = None,
) -> int:
    """Count active runs for an organisation (org-level run concurrency gate).

    Mirrors :func:`count_active_runs_for_pipeline` but scopes to the WHOLE org
    across all pipelines. ``include_pending`` selects the same two behaviours:

    * ``include_pending=False`` (dispatch admission gate): counts only runs
      that are actually executing or held (running/awaiting_human/claimed/
      unknown) — a pending run does not hold capacity. UNLIKE the pipeline
      gate, human-waiting runs (``awaiting_human``/``hitl_parked``) still
      count here: the org-wide worker pool is the global shared resource the
      org-level ``run_concurrency_limit`` exists to bound, and parked runs
      must not escape that bound (FAR-604 D1).
    * ``include_pending=True`` (quota semantics): counts all non-terminal runs
      including ``pending``.

    ``exclude_run_id`` lets a pending run avoid counting itself. The explicit
    ``organisation_id`` filter makes the query cross-tenant safe on top of RLS
    (like :func:`count_active_sandbox_runs_for_org`) — a caller must still set
    RLS org context before invoking.
    """
    return await _count_active_runs(
        session,
        org_id=org_id,
        pipeline_id=None,
        include_pending=include_pending,
        exclude_run_id=exclude_run_id,
    )


def _graph_contains_sandbox_agent(graph_json: dict[str, Any] | None) -> bool:
    """Top-level scan for any ``sandbox_agent`` node in a snapshot graph.

    Fail-open: ``None``, non-dicts, and missing ``nodes`` return ``False``
    (treat as non-sandbox, never block). Only the top-level ``nodes`` list is
    scanned — composite pipelines ARE compilable today: snapshots are expanded
    at creation time (``create_snapshot_from_live_graph``), so any sandbox
    sub-node of a composite template appears directly in the snapshot's
    top-level ``nodes`` and is found by this scan.
    """
    if not isinstance(graph_json, dict):
        return False
    nodes = graph_json.get("nodes")
    if not isinstance(nodes, list):
        return False
    return any(isinstance(n, dict) and n.get("node_type") == "sandbox_agent" for n in nodes)


async def count_active_sandbox_runs_for_org(
    session: AsyncSession,
    org_id: uuid.UUID,
    exclude_run_id: uuid.UUID | None = None,
) -> int:
    """Count ``running`` sandbox-agent runs for an organisation.

    Only ``running`` runs whose snapshot graph contains a ``sandbox_agent``
    node count against the org sandbox cap. It is the sole executing state;
    pending, awaiting_human, and claimed runs hold no live sandbox — and
    neither do non-sandbox pipelines, so they must not consume a slot (B5).
    The explicit ``organisation_id`` filter makes the query cross-tenant safe
    on top of RLS; the snapshots join runs under the same RLS context.
    """
    stmt = (
        select(PipelineSnapshot.graph_json)
        .join(Run, Run.snapshot_id == PipelineSnapshot.id)
        .where(
            Run.organisation_id == org_id,
            Run.status == "running",
            Run.cancellation_requested.is_(False),
        )
    )
    if exclude_run_id is not None:
        stmt = stmt.where(Run.id != exclude_run_id)
    rows: Iterable[dict[str, Any] | None] = (await session.execute(stmt)).scalars()
    return sum(1 for graph_json in rows if _graph_contains_sandbox_agent(graph_json))


# ---------------------------------------------------------------------------
# Runner-dispatch marker SQL fragments (FAR-594 D8) — the SINGLE source.
#
# The DB layer owns the count body (core imports db, never the reverse), so
# these live here and every consumer — including core.runner_capacity's
# documentation of the vocabulary — references this module. Compile-time
# constants only: nothing user-controlled is ever interpolated.
#
# The tombstone exclusion matches the marker's ``state`` field PRECISELY
# (qa F13): a bare ``%cleared_at_hitl%`` substring would also exclude a
# marker whose attempt_key merely contains the literal. The provider
# attribution treats legacy tier-less markers as runner_docker (fail-safe —
# they can only be E2B-legacy or Docker, and Docker is the tier the
# default-cap bucket must not undercount).
# ---------------------------------------------------------------------------
RUNNER_TOMBSTONE_EXCLUSION_SQL = 'runs.sandbox_dispatch_state NOT LIKE \'%"state": "cleared_at_hitl"%\''
# The IN-list is the SQL face of ``core.runner_capacity.HOST_RESOURCE_PROVIDERS``
# (FAR-1051 added 'kubernetes' there so a Kubernetes dispatch counts toward the
# absent-key default cap instead of being silently uncounted); the two must be
# changed together — the Python set is the gate's membership test, this filter
# is the count's scope.
RUNNER_HOST_RESOURCE_FILTER_SQL = "COALESCE(CASE WHEN runs.sandbox_dispatch_state LIKE '%\"provider\"%' THEN substring(runs.sandbox_dispatch_state from '\"provider\"[[:space:]]*:[[:space:]]*\"([a-z_]+)\"') END, 'runner_docker') IN ('runner_docker', 'local', 'kubernetes')"


async def count_active_runner_dispatches_for_deployment(session: AsyncSession) -> int:
    """Count every live sandbox marker across the instance.

    This is the deploy-drain population: the same running/live-marker/
    tombstone semantics as the org capacity gate, without a tenant filter.
    """
    stmt = (
        select(func.count())
        .select_from(Run)
        .where(
            Run.status == "running",
            Run.sandbox_dispatch_state.isnot(None),
            text(RUNNER_TOMBSTONE_EXCLUSION_SQL),
        )
    )
    result = (await session.execute(stmt)).scalar_one()
    return int(result) if result is not None else 0


async def count_admission_deferred_runs(session: AsyncSession) -> tuple[int, datetime | None]:
    """Count the runs an active (or just-released) deploy drain deferred.

    The operator visibility surface on ``GET /api/v1/deployment``: a refused
    fire is not lost, it is a persisted ``pending`` run carrying
    ``admission_deferred_at``, and this is the count (plus the oldest marker, so
    an operator can see how long the drain has been holding work). Instance-wide
    by design — the drain is instance-wide, so the read runs on the system
    session (BYPASSRLS) like the sandbox-population count beside it. Deliberately
    unindexed (see migration 0381): a bounded scan on a rarely-called operator
    endpoint is cheaper than a write-blocking index build on ``runs``.
    """
    stmt = select(func.count(), func.min(Run.admission_deferred_at)).where(Run.admission_deferred_at.is_not(None))
    row = (await session.execute(stmt)).one_or_none()
    if row is None:
        return 0, None
    count, oldest = row
    return int(count or 0), oldest


async def count_active_runner_dispatches_for_org(
    session: AsyncSession,
    org_id: uuid.UUID,
    *,
    exclude_run_id: uuid.UUID | None = None,
    host_resource_only: bool = False,
) -> int:
    """Count runs with a LIVE runner dispatch for concurrency tracking (FAR-296 Phase 4b).

    Renamed from ``count_active_sandbox_leases_for_org`` (FAR-587); the count
    is marker-backed — it counts runs whose ``sandbox_dispatch_state`` holds a
    live dispatch marker.

    The population is always marker-backed: only ``running`` rows with a live
    marker count. ``awaiting_human``/``pending``/``claimed``/``unknown``/
    ``hitl_parked`` hold no live sandbox, and ``cleared_at_hitl`` tombstones are
    capacity-neutral. This remains true when the runner-capacity feature flag is
    disabled, so deployment drain and capacity accounting cannot disagree.


    The count EXCLUDES the run's own marker (``exclude_run_id``) so a
    re-dispatch of a run still carrying a fence-carrying stale marker cannot
    self-block.

    ``host_resource_only=True`` scopes the count to the host-resource
    providers (Docker + Local + Kubernetes — FAR-1051) for the absent-key
    Docker-tier default; the
    provider is attributed from the marker's JSON ``"provider"`` key, with
    legacy tier-less markers attributed to ``runner_docker`` (fail-safe — see
    ``farna.core.runner_capacity``).
    """
    stmt = (
        select(func.count())
        .select_from(Run)
        .where(
            Run.organisation_id == org_id,
            Run.status == "running",
            Run.sandbox_dispatch_state.isnot(None),
        )
    )
    if exclude_run_id is not None:
        stmt = stmt.where(Run.id != exclude_run_id)
    # A live marker is the source of truth in both feature-flag modes. A
    # cleared_at_hitl tombstone is explicitly capacity-neutral.
    stmt = stmt.where(text(RUNNER_TOMBSTONE_EXCLUSION_SQL))
    if host_resource_only:
        stmt = stmt.where(text(RUNNER_HOST_RESOURCE_FILTER_SQL))
    result = (await session.execute(stmt)).scalar_one()
    return int(result) if result is not None else 0


async def _read_org_int_limit(
    session: AsyncSession,
    org_id: uuid.UUID,
    key: str,
    min_value: int,
    max_value: int,
    log_prefix: str,
) -> int | None:
    """Read an org-level integer limit from ``settings_json`` (shared reader).

    ``None`` means no cap. Fail-open: a malformed value (non-dict settings,
    string, float, bool) or a missing org returns ``None`` with a warning and
    never raises. An out-of-range ``int`` is clamped to ``[min_value,
    max_value]`` so a direct-DB edit cannot crash the capacity check. The
    *log_prefix* selects the structured-log event namespace (e.g.
    ``sandbox_concurrency`` / ``run_concurrency``).
    """
    org = await get_organisation(session, org_id)
    if org is None:
        _log.warning(f"{log_prefix}.org_not_found", extra={"org_id": str(org_id)})
        return None
    settings = org.settings_json
    if not isinstance(settings, dict):
        _log.warning(f"{log_prefix}.settings_not_dict", extra={"org_id": str(org_id)})
        return None
    raw = settings.get(key)
    if raw is None:
        return None
    if not _is_valid_int_limit_value(raw):
        _log.warning(
            f"{log_prefix}.invalid_type",
            # nosemgrep: python-duplicate-string-literal -- pre-existing duplicate literal; baseline span shifted by this change
            extra={"org_id": str(org_id), "value": repr(raw)},
        )
        return None
    if raw < min_value or raw > max_value:
        _log.warning(
            f"{log_prefix}.out_of_range",
            extra={"org_id": str(org_id), "value": raw},
        )
        return max(min_value, min(max_value, raw))
    return raw


@dataclass(frozen=True)
class SandboxConcurrencyLimit:
    """Resolved org sandbox/runner capacity contract (FAR-589 D3b).

    One reader, one contract, consumed by all five call sites (dispatch gate,
    HITL pre-check, claim-time cap read, resume gate, admin GET endpoint).
    ``cap`` is the resolved cap; ``is_default`` marks the ABSENT-key case
    (the Docker-tier default) so D8's gate can scope its provider-filtered
    count to it, and the admin UI can render "4 (default)".
    """

    cap: int | None
    is_default: bool = False

    @property
    def enforced_cap(self) -> int | None:
        """The cap the flag-off-window gates enforce.

        Flag-off + absent key means NO gate: the Docker-tier default
        (``is_default=True``) activates only with D8's short-lived rollout
        flag — the unfiltered racy count must never enforce default-4, or the
        rollout window silently caps the dogfood org's E2B workload at 4.
        Explicit values (including ``0`` deny-all) and explicit ``null``
        (no gate) enforce on every path.
        """
        if self.is_default:
            return None
        return self.cap


def _resolve_sandbox_concurrency_limit(settings: Any, org_id: uuid.UUID) -> SandboxConcurrencyLimit:
    """Pure resolver for the ``sandbox_concurrency_limit`` key (FAR-589 D3b).

    Distinguishes the previously-conflated ABSENT key (Docker-tier default 4,
    ``is_default=True``) from an explicit ``null`` (no gate). The clamp range
    drops the old ``_SANDBOX_CONCURRENCY_MIN = 1`` floor — ``0`` is now a
    meaningful value (deny-all) — so out-of-range values clamp to ``[0, 100]``.
    Fail-open: a non-dict settings blob or a non-int value resolves to no gate
    with a warning; never raises.
    """
    if not isinstance(settings, dict):
        _log.warning(
            "sandbox_concurrency.settings_not_dict",
            extra={"org_id": str(org_id), "value_type": type(settings).__name__},
        )
        return SandboxConcurrencyLimit(cap=None)
    if _SANDBOX_CONCURRENCY_KEY not in settings:
        return SandboxConcurrencyLimit(cap=_SANDBOX_CONCURRENCY_DEFAULT, is_default=True)
    raw = settings[_SANDBOX_CONCURRENCY_KEY]
    if raw is None:
        return SandboxConcurrencyLimit(cap=None)
    if not _is_valid_int_limit_value(raw):
        _log.warning(
            "sandbox_concurrency.invalid_type",
            # nosemgrep: python-duplicate-string-literal -- pre-existing duplicate literal; baseline span shifted by this change
            extra={"org_id": str(org_id), "value": repr(raw)},
        )
        return SandboxConcurrencyLimit(cap=None)
    if raw < 0 or raw > _SANDBOX_CONCURRENCY_MAX:
        _log.warning(
            "sandbox_concurrency.out_of_range",
            extra={"org_id": str(org_id), "value": raw},
        )
        return SandboxConcurrencyLimit(cap=max(0, min(_SANDBOX_CONCURRENCY_MAX, raw)))
    return SandboxConcurrencyLimit(cap=raw)


async def get_sandbox_concurrency_limit(session: AsyncSession, org_id: uuid.UUID) -> "SandboxConcurrencyLimit":
    """Read the org's sandbox/runner concurrency contract from ``settings_json``.

    FAR-589 D3b semantics for the stored ``sandbox_concurrency_limit`` key
    (identifier frozen — no key rename, no data migration):

    - key ABSENT → Docker-tier default 4 (``is_default=True``)
    - explicit int → gates ALL runner dispatches; ``0`` = deny-all
    - explicit ``null`` → no gate
    - fail-open (missing org, non-dict settings, non-int value) → no gate,
      with a warning; never raises. An out-of-range int is clamped to
      ``[0, 100]`` so a direct-DB edit cannot crash the capacity gates.

    The absent-vs-null conflation is fixed: an absent key resolves to the
    Docker-tier default while an explicit ``null`` disables the gate. The
    Docker-tier PROVIDER FILTER and the rollout flag that activates default
    enforcement are D8's — until then the gates enforce
    :attr:`SandboxConcurrencyLimit.enforced_cap` only.
    """
    org = await get_organisation(session, org_id)
    if org is None:
        _log.warning("sandbox_concurrency.org_not_found", extra={"org_id": str(org_id)})
        return SandboxConcurrencyLimit(cap=None)
    return _resolve_sandbox_concurrency_limit(org.settings_json, org_id)


async def get_org_run_concurrency_limit(session: AsyncSession, org_id: uuid.UUID) -> int | None:
    """Read the org's run concurrency limit from ``settings_json``.

    ``None`` means no cap. Fail-open: a malformed value (non-dict settings,
    string, float, bool) or a missing org returns ``None`` with a warning and
    never raises. An out-of-range ``int`` is clamped to ``[1, 100]`` so a
    direct-DB edit cannot crash the dispatch-time admission gate.
    """
    return await _read_org_int_limit(
        session,
        org_id,
        _RUN_CONCURRENCY_KEY,
        _RUN_CONCURRENCY_MIN,
        _RUN_CONCURRENCY_MAX,
        "run_concurrency",
    )


async def get_run_api_key_ttl_seconds(session_factory: Any, org_id: uuid.UUID, node_timeout_seconds: int) -> int:
    """Per-run API-key TTL for script-mode sandboxes (FAR-296 Phase 3b).

    TTL = max(RUN_API_KEY_DEFAULT_TTL_SECONDS, node_timeout_seconds + 5 min),
    capped by the org-level ``run_api_key_max_ttl_seconds`` setting (default
    3600 = 1 hour). The floor comes from the ``run_api_key_default_ttl_seconds``
    setting (default 900 = 15 min) so operators can tune the leaked-key
    exposure window without redeploying. Read via the existing org
    settings_json resolution pattern (``_read_org_int_limit``) on a fresh
    session. Fail-open: a settings/org read failure falls back to the defaults.
    """
    from farna.db.rls import set_rls_org
    from farna.settings import get_settings

    settings_floor = 900
    org_max = 3600
    try:
        settings_floor = int(get_settings().run_api_key_default_ttl_seconds)
        async with session_factory() as session, session.begin():
            await set_rls_org(session, org_id)
            raw = await _read_org_int_limit(
                session,
                org_id,
                "run_api_key_max_ttl_seconds",
                300,
                86400,
                "run_api_key_ttl",
            )
            if raw is not None:
                org_max = raw
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.exception("run_api_key_ttl.read_failed", extra={"org_id": str(org_id)})
    return min(max(settings_floor, node_timeout_seconds + 300), org_max)


def _percentile(sorted_data: list[float], p: float) -> float:
    """Linear interpolation percentile."""
    if not sorted_data:
        return 0.0
    k = (len(sorted_data) - 1) * p / 100
    f = int(k)
    c = min(f + 1, len(sorted_data) - 1)
    return sorted_data[f] + (k - f) * (sorted_data[c] - sorted_data[f])


def _empty_run_stats() -> dict[str, Any]:
    """Zero-shaped stats response for an empty window (same shape as a full one)."""
    return {
        # nosemgrep: python-duplicate-string-literal -- pre-existing duplicate literal; baseline span shifted by this change
        "total_runs": 0,
        "success_rate": 0.0,
        "avg_duration_ms": 0,
        "p50_duration_ms": 0,
        "p95_duration_ms": 0,
        "p99_duration_ms": 0,
        "runs_by_day": [],
        "failure_by_reason": [],
        "avg_duration_by_day": [],
    }


async def _get_dialect_name(session: AsyncSession) -> str:
    """Return the active SQLAlchemy dialect name (e.g. 'postgresql')."""
    bind = session.get_bind()
    if asyncio.iscoroutine(bind):
        bind = await bind
    return bind.dialect.name


# Public alias (qa F15): core modules that need a dialect guard (the HITL gate
# coalescing's Postgres-only advisory lock / server-side JSON key filter) read
# the same helper instead of reimplementing the bind dance.
get_dialect_name = _get_dialect_name


async def get_run_stats(
    session: AsyncSession,
    period: str = "30d",
    account_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    """Aggregated run stats for the given period (7d|30d|90d).

    Postgres computes the p50/p95/p99 duration percentiles in SQL via
    ``percentile_cont`` so the endpoint does not load every run in the window
    into Python. The generic backend (SQLite, test-only) falls back to loading runs
    and computing percentiles in Python because ``percentile_cont`` is
    Postgres-only. The response shape is identical on both paths.
    """
    days = {"7d": 7, "30d": 30, "90d": 90}.get(period, 30)
    cutoff = datetime.now(UTC) - timedelta(days=days)

    dialect = await _get_dialect_name(session)
    if dialect == "postgresql":
        if account_id is None:
            return await _get_run_stats_postgres(session, cutoff)
        return await _get_run_stats_postgres(session, cutoff, account_id=account_id)
    if account_id is None:
        return await _get_run_stats_python(session, cutoff)
    return await _get_run_stats_python(session, cutoff, account_id=account_id)


def _completed_durations_ms(completed_runs: list[Run]) -> list[int]:
    """Wall-clock durations (ms) of completed runs, sorted ascending."""
    return sorted(int((r.completed_at - r.started_at).total_seconds() * 1000) for r in completed_runs if r.completed_at is not None and r.started_at is not None)


def _runs_by_day(runs: list[Run]) -> dict[str, dict[str, int]]:
    """Per-day total / success / failed run counts."""
    by_day: dict[str, dict[str, int]] = defaultdict(lambda: {"count": 0, "success": 0, "failed": 0})
    for r in runs:
        day = r.created_at.strftime(_DAY_FORMAT)
        by_day[day]["count"] += 1
        if r.status == "complete":
            by_day[day]["success"] += 1
        # FAR-707: a business-expected outcome is never a failure bucket entry.
        elif _is_failure_bucket_status(r.status) and not _is_benign_run(r):
            by_day[day]["failed"] += 1
    return by_day


def _duration_by_day(completed_runs: list[Run]) -> dict[str, list[int]]:
    """Per-day duration samples (ms) of completed runs."""
    dur_by_day: dict[str, list[int]] = defaultdict(list)
    for r in completed_runs:
        day = r.created_at.strftime(_DAY_FORMAT)
        if r.completed_at is None or r.started_at is None:
            continue
        ms = int((r.completed_at - r.started_at).total_seconds() * 1000)
        dur_by_day[day].append(ms)
    return dur_by_day


def _failure_reason_counts(runs: list[Run]) -> dict[str, int]:
    """Counts of failure-reason statuses by their ``error_code``.

    FAR-707: benign (business-expected) runs are dropped — an expected
    ``agent.failed`` rebase conflict must not inflate its own error-code
    cluster, which is exactly the pollution the benign class exists to stop.
    """
    failure_reasons: dict[str, int] = defaultdict(int)
    for r in runs:
        if _is_failure_reason_status(r.status) and r.error_code and not _is_benign_run(r):
            failure_reasons[r.error_code] += 1
    return failure_reasons


def _stats_window_filters(cutoff: datetime, account_id: uuid.UUID | None) -> list[Any]:
    """Shared ``Run``/``Pipeline`` predicates for a run-stats window.

    Both stats paths (generic Python and the Postgres fast path) select over the
    same window and the same tenant boundary, so the predicate list is built
    once here: the run's stamped owner with the pipeline's owner as the NULL
    fallback (a pre-stamp run can never widen the boundary).
    """
    filters: list[Any] = [
        Run.created_at >= cutoff,
        Pipeline.deleted_at.is_(None),
    ]
    if account_id is not None:
        filters.append(account_team_scope_clause(func.coalesce(Run.owner_team_id, Pipeline.owner_team_id), account_id))
    return filters


async def _get_run_stats_python(
    session: AsyncSession,
    cutoff: datetime,
    *,
    account_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    """Generic-backend fallback: load runs into Python, compute percentiles locally."""
    result = await session.execute(select(Run).join(Pipeline, Run.pipeline_id == Pipeline.id).where(*_stats_window_filters(cutoff, account_id)).order_by(Run.created_at))
    runs: list[Run] = list(result.scalars().all())

    if not runs:
        return _empty_run_stats()
    return _python_run_stats(runs)


def _runs_with_durations(runs: list[Run]) -> list[Run]:
    """The duration sample set: runs carrying BOTH ``started_at`` and ``completed_at``."""
    return [r for r in runs if r.completed_at and r.started_at]


def _success_rate(runs: list[Run]) -> float:
    """Completed share of the NON-benign runs (FAR-707 denominator rule).

    FAR-707: business-expected outcomes leave the failure rate entirely — they
    leave the DENOMINATOR too, so an expected rebase conflict can never dilute
    the rate. ``total_runs`` stays the raw volume (it is a count of runs, not a
    rate); only the rate is recomputed over the non-benign set.
    """
    if not runs:
        return 0.0
    success_count = sum(1 for r in runs if r.status == "complete")
    rate_denominator = sum(1 for r in runs if not _is_benign_run(r))
    if rate_denominator <= 0:
        return 0.0
    return round(success_count / rate_denominator, 4)


def _mean_duration_ms(durations_ms: list[int]) -> int:
    """Integer mean of the duration samples (0 for an empty sample set)."""
    return int(sum(durations_ms) / len(durations_ms)) if durations_ms else 0


def _python_run_stats(runs: list[Run]) -> dict[str, Any]:
    """Build the stats response from already-loaded runs.

    The SHAPE is identical to the Postgres fast path's (both return the same
    keys), so a caller cannot tell which backend answered.
    """
    completed_runs = _runs_with_durations(runs)
    durations_ms = _completed_durations_ms(completed_runs)
    by_day = _runs_by_day(runs)
    dur_by_day = _duration_by_day(completed_runs)
    failure_reasons = _failure_reason_counts(runs)

    return {
        "total_runs": len(runs),
        "success_rate": _success_rate(runs),
        "avg_duration_ms": _mean_duration_ms(durations_ms),
        "p50_duration_ms": int(_percentile([float(x) for x in durations_ms], 50)),
        "p95_duration_ms": int(_percentile([float(x) for x in durations_ms], 95)),
        "p99_duration_ms": int(_percentile([float(x) for x in durations_ms], 99)),
        "runs_by_day": [{"date": d, **v} for d, v in sorted(by_day.items())],
        "failure_by_reason": [{"reason": r, "count": c} for r, c in sorted(failure_reasons.items(), key=lambda x: -x[1])],
        "avg_duration_by_day": [{"date": d, "avg_ms": int(sum(v) / len(v))} for d, v in sorted(dur_by_day.items())],
    }


async def _get_run_stats_postgres(
    session: AsyncSession,
    cutoff: datetime,
    *,
    account_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    """Postgres fast path: duration percentiles computed in SQL via ``percentile_cont``.

    RLS scoping still applies — the queries are ORM selects against ``Run`` and
    ``Pipeline`` and the route sets the org context with ``set_rls_org`` before
    calling this function. NULL durations are excluded from the percentile
    aggregates (a run without both ``started_at`` and ``completed_at`` has no
    duration); an empty percentile group yields ``None`` in the response.
    """
    duration_ms = func.extract("epoch", Run.completed_at - Run.started_at) * 1000
    base_where = _stats_window_filters(cutoff, account_id)
    day = cast(Run.created_at, Date).label("day")

    day_rows = await _postgres_day_rows(session, day, duration_ms, base_where)

    total = sum(int(row.run_count) for row in day_rows)
    if total == 0:
        return _empty_run_stats()

    overall = await _postgres_duration_overall(session, duration_ms, base_where)
    failure_rows = await _postgres_failure_rows(session, base_where)

    return _postgres_run_stats_payload(day_rows, overall, failure_rows)


async def _postgres_day_rows(
    session: AsyncSession,
    day: Any,
    duration_ms: Any,
    base_where: list[Any],
) -> list[Any]:
    """Per-day count/success/failed buckets plus per-day average duration.

    A day with runs but no completed durations has a NULL avg and is omitted,
    which matches the generic path (days only appear once they have a
    duration). FAR-707: ``benign_count`` is the per-day business-expected total
    (so the rate's denominator can be recomputed) and the ``failed`` bucket
    skips those rows.
    """
    return list(
        (
            await session.execute(
                select(
                    day,
                    func.count().label("run_count"),
                    func.sum(case((Run.status == "complete", 1), else_=0)).label("success"),
                    func.sum(case((and_(Run.status.in_(_FAILURE_BUCKET_STATUSES), _NOT_BENIGN_PREDICATE), 1), else_=0)).label("failed"),
                    _benign_case_sum().label("benign_count"),
                    func.avg(duration_ms).label("avg_duration"),
                )
                .select_from(Run)
                .join(Pipeline, Run.pipeline_id == Pipeline.id)
                .where(*base_where)
                .group_by(day)
            )
        ).all()
    )


async def _postgres_duration_overall(
    session: AsyncSession,
    duration_ms: Any,
    base_where: list[Any],
) -> Any:
    """Whole-window duration percentiles + mean over completed runs.

    Both ``started_at`` and ``completed_at`` must be present. ``percentile_cont``
    ignores NULLs and returns NULL for an empty group, so the response
    null-guards each percentile.
    """
    return (
        await session.execute(
            select(
                func.percentile_cont(0.5).within_group(duration_ms).label("p50"),
                func.percentile_cont(0.95).within_group(duration_ms).label("p95"),
                func.percentile_cont(0.99).within_group(duration_ms).label("p99"),
                func.avg(duration_ms).label("avg_duration"),
            )
            .select_from(Run)
            .join(Pipeline, Run.pipeline_id == Pipeline.id)
            .where(
                *base_where,
                Run.completed_at.is_not(None),
                Run.started_at.is_not(None),
            )
        )
    ).one()


async def _postgres_failure_rows(session: AsyncSession, base_where: list[Any]) -> list[Any]:
    """Failure reason breakdown for failed / check_failed runs carrying an error code.

    FAR-707: benign (business-expected) rows are excluded so an expected
    failure never inflates its own error-code cluster.
    """
    return list(
        (
            await session.execute(
                select(Run.error_code, func.count())
                .select_from(Run)
                .join(Pipeline, Run.pipeline_id == Pipeline.id)
                .where(
                    *base_where,
                    Run.status.in_(_FAILURE_REASON_STATUSES),
                    Run.error_code.is_not(None),
                    Run.error_code != "",
                    _NOT_BENIGN_PREDICATE,
                )
                .group_by(Run.error_code)
            )
        ).all()
    )


def _postgres_run_stats_payload(
    day_rows: list[Any],
    overall: Any,
    failure_rows: list[Any],
) -> dict[str, Any]:
    """Assemble the Postgres stats response from the three aggregate reads."""
    total = sum(int(row.run_count) for row in day_rows)
    p50 = overall.p50
    p95 = overall.p95
    p99 = overall.p99
    avg_duration = overall.avg_duration

    success_count = sum(int(row.success) for row in day_rows)
    benign_total = sum(int(row.benign_count or 0) for row in day_rows)
    # FAR-707: the rate's denominator drops business-expected outcomes (see the
    # generic path's comment); ``total_runs`` stays the raw volume.
    rate_denominator = total - benign_total
    success_rate = round(success_count / rate_denominator, 4) if rate_denominator > 0 else 0.0

    return {
        "total_runs": total,
        "success_rate": success_rate,
        "avg_duration_ms": int(avg_duration) if avg_duration is not None else 0,
        "p50_duration_ms": int(p50) if p50 is not None else None,
        "p95_duration_ms": int(p95) if p95 is not None else None,
        "p99_duration_ms": int(p99) if p99 is not None else None,
        "runs_by_day": [{"date": str(row.day), "count": int(row.run_count), "success": int(row.success), "failed": int(row.failed)} for row in sorted(day_rows, key=attrgetter("day"))],
        "failure_by_reason": [{"reason": reason, "count": int(count)} for reason, count in sorted(failure_rows, key=lambda item: -int(item[1]))],
        "avg_duration_by_day": [{"date": str(row.day), "avg_ms": int(row.avg_duration)} for row in sorted(day_rows, key=attrgetter("day")) if row.avg_duration is not None],
    }


async def get_run_heatmap(
    session: AsyncSession,
    year: int,
    account_id: uuid.UUID | None = None,
) -> list[dict[str, Any]]:
    """Run counts per day for the given year (for calendar heatmap)."""
    cutoff_start = datetime(year, 1, 1, tzinfo=UTC)
    cutoff_end = datetime(year + 1, 1, 1, tzinfo=UTC)

    filters: list[Any] = [
        Run.created_at >= cutoff_start,
        Run.created_at < cutoff_end,
        Pipeline.deleted_at.is_(None),
    ]
    if account_id is not None:
        filters.append(account_team_scope_clause(func.coalesce(Run.owner_team_id, Pipeline.owner_team_id), account_id))
    result = await session.execute(select(Run).join(Pipeline, Run.pipeline_id == Pipeline.id).where(*filters).order_by(Run.created_at))
    runs: list[Run] = list(result.scalars().all())

    by_day: dict[str, int] = defaultdict(int)
    for r in runs:
        by_day[r.created_at.strftime(_DAY_FORMAT)] += 1

    return [{"date": d, "count": c} for d, c in sorted(by_day.items())]


async def batch_delete_old_terminal_runs(
    session: AsyncSession,
    *,
    max_age_days: int = 90,
    batch_size: int = 500,
) -> int:
    """Delete terminal runs older than *max_age_days* in batches.

    Only affects runs with a terminal status (``TERMINAL_STATUSES``).
    Returns total deleted count.

    FAR-3134: also enforces the (shorter) run-event retention window here, so
    the existing hourly retention cron bounds ``run_events`` without a second
    schedule. Event deletion is best-effort relative to the run purge: a failure
    is logged and does not roll back or fail the run deletion (which also
    cascades the events of the runs it removes).
    """
    cutoff = datetime.now(UTC) - timedelta(days=max_age_days)
    deleted_total = 0
    while True:
        ids = list(
            (
                await session.execute(
                    select(Run.id)
                    .where(
                        Run.status.in_(TERMINAL_STATUSES),
                        Run.created_at < cutoff,
                    )
                    .limit(batch_size)
                )
            )
            .scalars()
            .all()
        )
        if not ids:
            break
        await delete_run_budget_reservations_for_runs(session, run_ids=ids)
        await session.execute(delete(Run).where(Run.id.in_(ids)))
        deleted_total += len(ids)
        if len(ids) < batch_size:
            break
    await _purge_run_events_best_effort(session)
    return deleted_total


async def _purge_run_events_best_effort(session: AsyncSession) -> None:
    """Run the event-retention sweep; log and continue on failure.

    The run purge is the primary retention action and must not be failed by the
    secondary event sweep. ``purge_expired_run_events`` is idempotent, so the
    next hourly tick picks the rows up again.
    """
    from farna.db.crud.run_events import purge_expired_run_events

    try:
        await purge_expired_run_events(session)
    except Exception:
        _log.exception("run_retention.event_purge_failed")


async def purge_runs(
    session: AsyncSession,
    *,
    older_than: str,
    batch_size: int = 500,
) -> dict[str, int]:
    """Delete terminal runs completed before *older_than* date, in batches.

    Requires RLS org context to be set by the caller.
    Returns dict with ``deleted_run_count``.
    """
    try:
        cutoff = datetime.strptime(older_than, _DAY_FORMAT).replace(tzinfo=UTC)
    except ValueError as exc:
        raise ValueError(f"Invalid date format: '{older_than}'. Expected YYYY-MM-DD.") from exc
    deleted_total = 0
    while True:
        ids = list(
            (
                await session.execute(
                    select(Run.id)
                    .where(
                        Run.status.in_(TERMINAL_STATUSES),
                        Run.completed_at < cutoff,
                    )
                    .limit(batch_size)
                )
            )
            .scalars()
            .all()
        )
        if not ids:
            break
        await delete_run_budget_reservations_for_runs(session, run_ids=ids)
        await session.execute(delete(Run).where(Run.id.in_(ids)))
        deleted_total += len(ids)
        if len(ids) < batch_size:
            break
    return {"deleted_run_count": deleted_total}


async def cancel_run(
    session: AsyncSession,
    run_id: uuid.UUID,
    error_code: str = "cancelled",
) -> uuid.UUID | None:
    """Atomically cancel a run that is still in pending/running status."""
    if error_code not in CAPACITY_MARKERS:
        error_code = _canonicalize_error_for_write(error_code, None)[0] or error_code
    result = await session.execute(
        text("""
            UPDATE runs
            SET status = 'failed',
                error_code = :error_code,
                completed_at = NOW()
            WHERE id = :run_id
              AND status IN ('running', 'pending')
            RETURNING id
        """),
        {"error_code": error_code, "run_id": run_id},
    )
    row = result.fetchone()
    if row:
        cancelled_id = uuid.UUID(str(row[0]))
        _log.warning("CRUD cancelled run %s with error_code=%s", run_id, error_code)
        await _settle_reservation_best_effort(session, run_id=cancelled_id, actual_usd=None)
        return cancelled_id
    return None


ONBOARDING_IDEMPOTENCY_KEY_FIELD = "_onboarding_idempotency_key"
ONBOARDING_IDEMPOTENCY_FINGERPRINT_FIELD = "_onboarding_idempotency_fingerprint"
_MANUAL_TRIGGER_TYPE = "manual"


async def acquire_onboarding_idempotency_lock(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    account_id: uuid.UUID,
    idempotency_key: str,
) -> None:
    """Serialise concurrent manual run creation for one caller idempotency key."""
    if await _get_dialect_name(session) != "postgresql":
        return
    lock_name = f"onboarding_run:{org_id}:{account_id}:{idempotency_key}"
    await session.execute(text("SELECT pg_advisory_xact_lock(hashtext(:lock_name))"), {"lock_name": lock_name})


async def find_run_by_onboarding_idempotency_key(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    account_id: uuid.UUID,
    idempotency_key: str,
) -> Run | None:
    """Return the manual run already stamped with *idempotency_key* for this caller."""
    from typing import cast as _typing_cast

    if await _get_dialect_name(session) == "postgresql":
        stmt = (
            select(Run)
            .join(PipelineSnapshot, PipelineSnapshot.id == Run.snapshot_id)
            .options(selectinload(Run.pipeline), selectinload(Run.snapshot))
            .where(
                Run.organisation_id == org_id,
                Run.account_id == account_id,
                Run.trigger_type == _MANUAL_TRIGGER_TYPE,
                func.jsonb_extract_path_text(PipelineSnapshot.config_json, ONBOARDING_IDEMPOTENCY_KEY_FIELD) == idempotency_key,
            )
            .order_by(Run.created_at.asc())
            .limit(1)
        )
        return (await session.execute(stmt)).scalar_one_or_none()
    rows = (
        await session.execute(
            select(Run, PipelineSnapshot.config_json)
            .join(PipelineSnapshot, PipelineSnapshot.id == Run.snapshot_id)
            .options(selectinload(Run.pipeline), selectinload(Run.snapshot))
            .where(
                Run.organisation_id == org_id,
                Run.account_id == account_id,
                Run.trigger_type == _MANUAL_TRIGGER_TYPE,
            )
            .order_by(Run.created_at.desc())
            .limit(500)
        )
    ).all()
    for candidate, config_json in reversed(rows):
        config = config_json if isinstance(config_json, Mapping) else {}
        if config.get(ONBOARDING_IDEMPOTENCY_KEY_FIELD) == idempotency_key:
            return _typing_cast("Run", candidate)
    return None


async def stamp_onboarding_idempotency_key(
    session: AsyncSession,
    run: Run,
    idempotency_key: str,
    fingerprint: str,
) -> None:
    """Stamp the engine-managed idempotency key and request fingerprint onto the frozen snapshot config."""
    snapshot = (await session.execute(select(PipelineSnapshot).where(PipelineSnapshot.id == run.snapshot_id))).scalar_one_or_none()
    if snapshot is None:
        raise RuntimeError(f"cannot stamp idempotency key: run snapshot {run.snapshot_id} was not found")
    config = dict(snapshot.config_json) if isinstance(snapshot.config_json, Mapping) else {}
    config[ONBOARDING_IDEMPOTENCY_KEY_FIELD] = idempotency_key
    config[ONBOARDING_IDEMPOTENCY_FINGERPRINT_FIELD] = fingerprint
    snapshot.config_json = config
    await session.flush()


async def _snapshot_version(session: AsyncSession, snapshot_id: uuid.UUID) -> int | None:
    value = (await session.execute(select(PipelineSnapshot.snapshot_version).where(PipelineSnapshot.id == snapshot_id))).scalar_one_or_none()
    return value if isinstance(value, int) else None
