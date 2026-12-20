#!/usr/bin/env python3
"""Rolling internal merge-queue cost ledger (FAR-3478, ADR 074 item 7).

This is internal tooling for the batch integration queue, not a product
feature. It gives the locked merge-queue workflow one durable, single-writer
account of committed and consumed runner, sandbox and model spend:

``reserve``
    Atomically reserve the worst-case cost of ``validation``, ``repair`` or
    ``diagnostic`` work BEFORE that work is dispatched. Budget selection is by
    kind:

    * ``repair`` and ``diagnostic`` are optional work and use the optional
      thresholds (``max_runner_minutes`` / ``max_cost_usd`` and their warn
      pair). A projection above the optional max is refused; at or above the
      warn threshold it reserves with a warning.
    * ``validation`` is required work and uses the validation thresholds. A
      projection between the validation warn threshold (normally the optional
      max) and the validation hard safety ceiling reserves with a loud warning
      (never refuses inside the ceiling); a projection above the hard ceiling
      is refused.

    A reservation is also refused when the accounting state is unknown
    (malformed state, invalid/missing config or an unmatched provider record).
    Block and unknown always fail closed; strictest verdict wins.

``settle`` / ``reconcile``
    Reconcile reservations against actuals supplied from provider/GitHub
    records. A terminal record (complete, partial, cancelled, failed or
    explicitly not_dispatched) settles the actual charge and releases only the
    component-wise amount that is confirmed unused. A non-terminal record is
    retained as provisional evidence and releases nothing. A reservation with
    no terminal record after ``orphan_after_minutes`` becomes ``orphan``: it
    keeps its full worst-case hold (nothing is released) and can still be
    settled later when a record arrives.

    Orphan holds are bounded. An orphan older than
    ``orphan_release_after_minutes`` (which must be no less than
    ``orphan_after_minutes``) with no terminal observation is moved to the
    terminal ``released`` state: its worst-case hold is removed from active
    rolling-window projections so an unobservable dispatch cannot pin the
    budget forever. ``actual`` stays null - release reimburses the worst-case
    hold and never pretends the true usage is known. Keys are sized so the
    budget is split deliberately: repairs/diagnostics hard-refuse above the
    optional max, while required validation may warn and run up to the hard
    safety ceiling. A late terminal observation for a released hold settles it
    normally (recording its evidence and actual charge); an unmatched observed
    record remains recorded as an accounting unknown and blocks new
    reservations until resolved explicitly.

``build-records`` / ``reconcile-run``
    Turn one merge-queue run's GitHub jobs payload plus the run's reservation
    outcomes into observation records for reconciliation.

Durability
==========
State is strict JSON on the dedicated ``merge-cost-ledger`` branch, mirroring
the batch-state store (FAR-3470): bounded reads/writes, duplicate-key and
non-finite rejection, one exclusive file lock per local writer, atomic file
replace, and a ``--force-with-lease`` push against the observed branch tip. A
moved remote ref rejects the write, so a second writer can never overwrite the
ledger. Every transition works on a copy and validates before committing; an
error leaves state untouched.

Standard library only. The module never performs network I/O and never calls a
provider API: provider/GitHub observations are supplied to it as files.
"""

from __future__ import annotations

import argparse
import contextlib
import copy
import importlib
import json
import math
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Self, cast

SCHEMA_VERSION = 1
MAX_STATE_BYTES = 512 * 1024
MAX_CONFIG_BYTES = 64 * 1024
MAX_RECORDS_BYTES = 2 * 1024 * 1024
MAX_RESERVATIONS = 2048
MAX_UNMATCHED = 128
MAX_EVIDENCE = 64
MAX_RESERVATION_ID_LENGTH = 128
MAX_RECORD_ID_LENGTH = 96
MAX_REFERENCE_LENGTH = 300
MAX_REASON_LENGTH = 500
MAX_TIMESTAMP_LENGTH = 64
MAX_WINDOW_HOURS = 24 * 90
GIT_TIMEOUT_SECONDS = 120
STATE_BRANCH_NAME = "merge-cost-ledger"
STATE_BRANCH_FILE = "merge_cost_ledger.json"

KIND_VALIDATION = "validation"
KIND_REPAIR = "repair"
KIND_DIAGNOSTIC = "diagnostic"
KIND_UNMATCHED = "unmatched"
DISPATCH_KINDS = frozenset({KIND_VALIDATION, KIND_REPAIR, KIND_DIAGNOSTIC})
ALL_KINDS = DISPATCH_KINDS | frozenset({KIND_UNMATCHED})

STATUS_RESERVED = "reserved"
STATUS_ORPHAN = "orphan"
STATUS_SETTLED = "settled"
STATUS_RELEASED = "released"
RESERVATION_STATUSES = frozenset({STATUS_RESERVED, STATUS_ORPHAN, STATUS_SETTLED, STATUS_RELEASED})

SOURCE_GITHUB = "github_actions"
SOURCE_PROVIDER = "provider"
SOURCE_WORKFLOW = "workflow"
SOURCE_MANUAL = "manual"
OBSERVATION_SOURCES = frozenset({SOURCE_GITHUB, SOURCE_PROVIDER, SOURCE_WORKFLOW, SOURCE_MANUAL})

OBS_IN_PROGRESS = "in_progress"
OBS_COMPLETE = "complete"
OBS_PARTIAL = "partial"
OBS_CANCELLED = "cancelled"
OBS_FAILED = "failed"
OBS_NOT_DISPATCHED = "not_dispatched"
NON_TERMINAL_OBSERVATION_STATES = frozenset({OBS_IN_PROGRESS, OBS_PARTIAL})
TERMINAL_OBSERVATION_STATES = frozenset({OBS_COMPLETE, OBS_PARTIAL, OBS_CANCELLED, OBS_FAILED, OBS_NOT_DISPATCHED})
OBSERVATION_STATES = TERMINAL_OBSERVATION_STATES | NON_TERMINAL_OBSERVATION_STATES

VERDICT_OK = "ok"
VERDICT_WARN = "warn"
VERDICT_BLOCK = "block"
VERDICT_UNKNOWN = "unknown"
VERDICT_PRECEDENCE: tuple[str, ...] = (VERDICT_OK, VERDICT_WARN, VERDICT_BLOCK, VERDICT_UNKNOWN)

COST_VECTOR_KEYS = frozenset({"runner_minutes", "sandbox_usd", "model_usd"})
LEDGER_KEYS = frozenset({"schema_version", "revision", "reservations", "unmatched"})
RESERVATION_KEYS = frozenset(
    {
        "reservation_id",
        "kind",
        "status",
        "created_at",
        "dispatch_ref",
        "worst_case",
        "actual",
        "observed_state",
        "settled_at",
        "released",
        "evidence",
        "reason",
    }
)
OBSERVATION_REQUIRED_KEYS = frozenset(
    {
        "source",
        "reference",
        "observed_at",
        "observed_state",
        "terminal",
        "runner_minutes",
        "sandbox_usd",
        "model_usd",
    }
)
OBSERVATION_OPTIONAL_KEYS = frozenset({"confirmed"})
RECORD_EXTRA_KEYS = frozenset({"record_id", "reservation_id", "dispatch_ref"})
CONFIG_KEYS = frozenset(
    {
        "schema_version",
        "window_hours",
        "max_runner_minutes",
        "warn_runner_minutes",
        "max_cost_usd",
        "warn_cost_usd",
        "validation_warn_runner_minutes",
        "validation_warn_cost_usd",
        "validation_max_runner_minutes",
        "validation_max_cost_usd",
        "runner_usd_per_minute",
        "orphan_after_minutes",
        "orphan_release_after_minutes",
        "worst_case",
    }
)
RATE_CONSISTENCY_TOLERANCE = 1e-6

_RESERVATION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_RECORD_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,95}$")
_BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$")
_REMOTE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_STATE_FILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SHA_RE = re.compile(r"^[0-9a-f]{40}([0-9a-f]{24})?$")


class LedgerError(Exception):
    """A merge-cost ledger operation could not complete safely (fail closed)."""


class LedgerInvalidError(LedgerError):
    """The ledger, config, observation or record is malformed."""


class LedgerStateError(LedgerError):
    """The ledger state conflicts with the requested operation."""


class LedgerConfigError(LedgerStateError):
    """The budget configuration is missing or invalid (accounting unknown)."""


class LedgerAccountingUnknownError(LedgerStateError):
    """Observed accounting state is incomplete (unknown, fail closed)."""


class LedgerBudgetError(LedgerError):
    """The projected spend would exceed the agreed budget."""


# ---------------------------------------------------------------------------
# Primitive validation helpers
# ---------------------------------------------------------------------------


def _is_number(value: object) -> bool:
    if isinstance(value, bool):
        return False
    if not isinstance(value, (int, float)):
        return False
    return math.isfinite(float(value))


def _require_number(value: object, field: str, *, positive: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise LedgerInvalidError(f"{field} must be a finite number, got {value!r}")
    number = float(value)
    if not math.isfinite(number):
        raise LedgerInvalidError(f"{field} must be a finite number, got {value!r}")
    if number < 0 or (positive and number <= 0):
        qualifier = "positive" if positive else "non-negative"
        raise LedgerInvalidError(f"{field} must be {qualifier}, got {value!r}")
    return number


def _require_str(value: object, field: str, *, max_length: int, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise LedgerInvalidError(f"{field} must be a string, got {type(value).__name__}")
    if not allow_empty and not value.strip():
        raise LedgerInvalidError(f"{field} must be non-empty")
    if len(value) > max_length:
        raise LedgerInvalidError(f"{field} exceeds the maximum length {max_length}")
    return value


def _require_dict(value: object, field: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise LedgerInvalidError(f"{field} must be an object, got {type(value).__name__}")
    return cast(dict[str, Any], value)


def _require_exact_keys(
    data: Mapping[str, Any],
    required: frozenset[str],
    field: str,
    *,
    optional: frozenset[str] = frozenset(),
) -> None:
    allowed = required | optional
    missing = sorted(required - set(data.keys()))
    if missing:
        raise LedgerInvalidError(f"{field} is missing required key(s) {missing}")
    extra = sorted(set(data.keys()) - allowed)
    if extra:
        raise LedgerInvalidError(f"{field} has unknown key(s) {extra}")


def _require_id(value: object, field: str) -> str:
    if not isinstance(value, str) or not _RESERVATION_ID_RE.match(value):
        raise LedgerInvalidError(f"{field} has an invalid identifier: {value!r}")
    return value


def _require_record_id(value: object, field: str = "record_id") -> str:
    if not isinstance(value, str) or not _RECORD_ID_RE.match(value):
        raise LedgerInvalidError(f"{field} has an invalid record identifier: {value!r}")
    return value


def _require_timestamp(value: object, field: str) -> datetime:
    text = _require_str(value, field, max_length=MAX_TIMESTAMP_LENGTH)
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise LedgerInvalidError(f"{field} is not an ISO timestamp: {text!r}") from exc
    if parsed.tzinfo is None:
        raise LedgerInvalidError(f"{field} must carry a timezone offset: {text!r}")
    return parsed.astimezone(UTC)


def _normalise_now(now: datetime) -> datetime:
    if not isinstance(now, datetime):
        raise LedgerInvalidError("now must be a datetime")
    if now.tzinfo is None:
        raise LedgerInvalidError("now must be timezone-aware")
    return now.astimezone(UTC)


def _iso(now: datetime) -> str:
    return _normalise_now(now).isoformat().replace("+00:00", "Z")


def _reject_constant(value: str) -> Any:
    raise LedgerInvalidError(f"JSON contains a non-finite constant {value!r}")


def _reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise LedgerInvalidError(f"JSON contains duplicate key {key!r}")
        result[key] = value
    return result


# ---------------------------------------------------------------------------
# Cost vectors, observations, ledger and config validation
# ---------------------------------------------------------------------------


def validate_cost_vector(value: object, field: str) -> dict[str, float]:
    data = _require_dict(value, field)
    _require_exact_keys(data, COST_VECTOR_KEYS, field)
    return {
        "runner_minutes": _require_number(data["runner_minutes"], f"{field}.runner_minutes"),
        "sandbox_usd": _require_number(data["sandbox_usd"], f"{field}.sandbox_usd"),
        "model_usd": _require_number(data["model_usd"], f"{field}.model_usd"),
    }


def zero_cost_vector() -> dict[str, float]:
    return {"runner_minutes": 0.0, "sandbox_usd": 0.0, "model_usd": 0.0}


def _vector_add(left: Mapping[str, float], right: Mapping[str, float]) -> dict[str, float]:
    return {key: float(left[key]) + float(right[key]) for key in COST_VECTOR_KEYS}


def _vector_max(left: Mapping[str, float], right: Mapping[str, float]) -> dict[str, float]:
    return {key: max(float(left[key]), float(right[key])) for key in COST_VECTOR_KEYS}


def _vector_release(worst_case: Mapping[str, float], actual: Mapping[str, float]) -> dict[str, float]:
    return {key: round(max(0.0, float(worst_case[key]) - float(actual[key])), 9) for key in COST_VECTOR_KEYS}


def _vectors_close(left: Mapping[str, float], right: Mapping[str, float]) -> bool:
    return all(math.isclose(float(left[key]), float(right[key]), rel_tol=0.0, abs_tol=1e-9) for key in COST_VECTOR_KEYS)


def _vector_positive(vector: Mapping[str, float]) -> bool:
    return any(float(vector[key]) > 0 for key in COST_VECTOR_KEYS)


def _cost_usd(vector: Mapping[str, float], runner_usd_per_minute: float) -> float:
    return float(vector["runner_minutes"]) * runner_usd_per_minute + float(vector["sandbox_usd"]) + float(vector["model_usd"])


def _observation_cost(observation: Mapping[str, Any]) -> dict[str, float]:
    return {
        "runner_minutes": float(observation["runner_minutes"]),
        "sandbox_usd": float(observation["sandbox_usd"]),
        "model_usd": float(observation["model_usd"]),
    }


def _require_observation_source(data: Mapping[str, Any], field: str) -> str:
    source = data["source"]
    if not isinstance(source, str) or source not in OBSERVATION_SOURCES:
        raise LedgerInvalidError(f"{field}.source is not recognised: {source!r}")
    return source


def _require_observation_state(data: Mapping[str, Any], field: str) -> str:
    state = data["observed_state"]
    if not isinstance(state, str) or state not in OBSERVATION_STATES:
        raise LedgerInvalidError(f"{field}.observed_state is not recognised: {state!r}")
    return state


def _validate_terminal_state(state: str, terminal: object, field: str) -> bool:
    if not isinstance(terminal, bool):
        raise LedgerInvalidError(f"{field}.terminal must be a boolean")
    if terminal and state not in TERMINAL_OBSERVATION_STATES:
        raise LedgerInvalidError(f"{field}.observed_state {state!r} cannot be terminal")
    if not terminal and state not in NON_TERMINAL_OBSERVATION_STATES:
        raise LedgerInvalidError(f"{field}.observed_state {state!r} must be terminal")
    return terminal


def _require_observation_costs(data: Mapping[str, Any], field: str, state: str) -> tuple[float, float, float]:
    runner_minutes = _require_number(data["runner_minutes"], f"{field}.runner_minutes")
    sandbox_usd = _require_number(data["sandbox_usd"], f"{field}.sandbox_usd")
    model_usd = _require_number(data["model_usd"], f"{field}.model_usd")
    if state == OBS_NOT_DISPATCHED and (runner_minutes > 0 or sandbox_usd > 0 or model_usd > 0):
        raise LedgerInvalidError(f"{field} records not_dispatched with non-zero cost")
    return runner_minutes, sandbox_usd, model_usd


def _require_confirmed(data: Mapping[str, Any], field: str, source: str) -> bool:
    confirmed = data.get("confirmed", False)
    if not isinstance(confirmed, bool):
        raise LedgerInvalidError(f"{field}.confirmed must be a boolean")
    if source == SOURCE_MANUAL and not confirmed:
        raise LedgerInvalidError(f"{field}: a manual observation requires confirmed=true")
    return confirmed


def validate_observation(value: object, field: str, *, allow_record_keys: bool = False) -> dict[str, Any]:
    data = _require_dict(value, field)
    optional = OBSERVATION_OPTIONAL_KEYS | (RECORD_EXTRA_KEYS if allow_record_keys else frozenset())
    _require_exact_keys(data, OBSERVATION_REQUIRED_KEYS, field, optional=optional)
    source = _require_observation_source(data, field)
    reference = _require_str(data["reference"], f"{field}.reference", max_length=MAX_REFERENCE_LENGTH)
    observed_at = _require_str(data["observed_at"], f"{field}.observed_at", max_length=MAX_TIMESTAMP_LENGTH)
    _require_timestamp(observed_at, f"{field}.observed_at")
    state = _require_observation_state(data, field)
    terminal = _validate_terminal_state(state, data["terminal"], field)
    runner_minutes, sandbox_usd, model_usd = _require_observation_costs(data, field, state)
    confirmed = _require_confirmed(data, field, source)
    observation: dict[str, Any] = {
        "source": source,
        "reference": reference,
        "observed_at": observed_at,
        "observed_state": state,
        "terminal": terminal,
        "runner_minutes": runner_minutes,
        "sandbox_usd": sandbox_usd,
        "model_usd": model_usd,
        "confirmed": confirmed,
    }
    if allow_record_keys:
        for key in ("record_id", "reservation_id", "dispatch_ref"):
            if key in data:
                observation[key] = data[key]
    return observation


def _validate_settled_reservation(
    field: str,
    *,
    actual_raw: object,
    observed_state: object,
    settled_at_raw: object,
    released_raw: object,
    worst_case: Mapping[str, float],
    evidence: Sequence[Mapping[str, Any]],
) -> tuple[dict[str, float], str, dict[str, float]]:
    if actual_raw is None:
        raise LedgerInvalidError(f"{field}: a settled reservation must record actual cost")
    actual = validate_cost_vector(actual_raw, f"{field}.actual")
    if not isinstance(observed_state, str) or observed_state not in TERMINAL_OBSERVATION_STATES:
        raise LedgerInvalidError(f"{field}: a settled reservation must carry a terminal observed_state")
    if settled_at_raw is None:
        raise LedgerInvalidError(f"{field}: a settled reservation must record settled_at")
    settled_at = _require_str(settled_at_raw, f"{field}.settled_at", max_length=MAX_TIMESTAMP_LENGTH)
    _require_timestamp(settled_at, f"{field}.settled_at")
    if released_raw is None:
        raise LedgerInvalidError(f"{field}: a settled reservation must record released cost")
    released = validate_cost_vector(released_raw, f"{field}.released")
    if not _vectors_close(released, _vector_release(worst_case, actual)):
        raise LedgerInvalidError(f"{field}.released does not equal the confirmed unused amount")
    if not evidence:
        raise LedgerInvalidError(f"{field}: a settled reservation must carry its evidence")
    return actual, settled_at, released


def _validate_released_reservation(
    field: str,
    *,
    actual_raw: object,
    observed_state: object,
    settled_at_raw: object,
    released_raw: object,
    worst_case: Mapping[str, float],
    evidence: Sequence[Mapping[str, Any]],
) -> dict[str, float]:
    if actual_raw is not None:
        raise LedgerInvalidError(f"{field}: a released orphan must not record actual cost (usage is unknown)")
    if observed_state is not None:
        raise LedgerInvalidError(f"{field}: a released orphan must not record an observed_state")
    if settled_at_raw is not None:
        raise LedgerInvalidError(f"{field}: a released orphan must not record settled_at")
    if released_raw is None:
        raise LedgerInvalidError(f"{field}: a released orphan must record the released hold")
    released = validate_cost_vector(released_raw, f"{field}.released")
    if not _vectors_close(released, worst_case):
        raise LedgerInvalidError(f"{field}.released must equal the full worst-case hold for a released orphan")
    if any(observation["terminal"] for observation in evidence):
        raise LedgerInvalidError(f"{field}: a released orphan must not carry terminal evidence; a terminal observation settles")
    return released


def _validate_reservation_settlement(
    field: str,
    *,
    status: str,
    actual_raw: object,
    observed_state: object,
    settled_at_raw: object,
    released_raw: object,
    worst_case: Mapping[str, float],
    evidence: Sequence[Mapping[str, Any]],
) -> tuple[dict[str, float] | None, str | None, dict[str, float] | None]:
    if status == STATUS_SETTLED:
        actual, settled_at, released = _validate_settled_reservation(
            field,
            actual_raw=actual_raw,
            observed_state=observed_state,
            settled_at_raw=settled_at_raw,
            released_raw=released_raw,
            worst_case=worst_case,
            evidence=evidence,
        )
        return actual, settled_at, released
    if status == STATUS_RELEASED:
        released = _validate_released_reservation(
            field,
            actual_raw=actual_raw,
            observed_state=observed_state,
            settled_at_raw=settled_at_raw,
            released_raw=released_raw,
            worst_case=worst_case,
            evidence=evidence,
        )
        return None, None, released
    unresolved_fields = (actual_raw, observed_state, settled_at_raw, released_raw)
    if any(value is not None for value in unresolved_fields):
        raise LedgerInvalidError(f"{field}: an unresolved reservation must not carry settlement fields")
    return None, None, None


def _validate_reservation(key: str, value: object) -> dict[str, Any]:
    field = f"reservations[{key!r}]"
    data = _require_dict(value, field)
    _require_exact_keys(data, RESERVATION_KEYS, field)
    reservation_id = _require_id(data["reservation_id"], f"{field}.reservation_id")
    if reservation_id != key:
        raise LedgerInvalidError(f"{field}.reservation_id does not match its map key {key!r}")
    kind = data["kind"]
    if not isinstance(kind, str) or kind not in ALL_KINDS:
        raise LedgerInvalidError(f"{field}.kind is not recognised: {kind!r}")
    status = data["status"]
    if not isinstance(status, str) or status not in RESERVATION_STATUSES:
        raise LedgerInvalidError(f"{field}.status is not recognised: {status!r}")
    created_at = _require_str(data["created_at"], f"{field}.created_at", max_length=MAX_TIMESTAMP_LENGTH)
    _require_timestamp(created_at, f"{field}.created_at")
    dispatch_ref_raw = data["dispatch_ref"]
    dispatch_ref = None if dispatch_ref_raw is None else _require_str(dispatch_ref_raw, f"{field}.dispatch_ref", max_length=MAX_REFERENCE_LENGTH)
    worst_case = validate_cost_vector(data["worst_case"], f"{field}.worst_case")
    evidence_raw = data["evidence"]
    if not isinstance(evidence_raw, list) or len(evidence_raw) > MAX_EVIDENCE:
        raise LedgerInvalidError(f"{field}.evidence must be a list of at most {MAX_EVIDENCE} observations")
    evidence = [validate_observation(item, f"{field}.evidence[{index}]") for index, item in enumerate(evidence_raw)]
    reason = _require_str(data["reason"], f"{field}.reason", max_length=MAX_REASON_LENGTH, allow_empty=True)
    if status == STATUS_RELEASED and not reason.strip():
        raise LedgerInvalidError(f"{field}: a released orphan must record the release reason")
    observed_state = data["observed_state"]
    actual, settled_at, released = _validate_reservation_settlement(
        field,
        status=status,
        actual_raw=data["actual"],
        observed_state=observed_state,
        settled_at_raw=data["settled_at"],
        released_raw=data["released"],
        worst_case=worst_case,
        evidence=evidence,
    )
    return {
        "reservation_id": reservation_id,
        "kind": kind,
        "status": status,
        "created_at": created_at,
        "dispatch_ref": dispatch_ref,
        "worst_case": worst_case,
        "actual": actual,
        "observed_state": observed_state,
        "settled_at": settled_at,
        "released": released,
        "evidence": evidence,
        "reason": reason,
    }


def _validate_unmatched(key: str, value: object) -> dict[str, Any]:
    field = f"unmatched[{key!r}]"
    data = _require_dict(value, field)
    _require_exact_keys(data, OBSERVATION_REQUIRED_KEYS | frozenset({"reason"}), field, optional=OBSERVATION_OPTIONAL_KEYS)
    observation = validate_observation({k: v for k, v in data.items() if k != "reason"}, field)
    observation["reason"] = _require_str(data["reason"], f"{field}.reason", max_length=MAX_REASON_LENGTH)
    return observation


def validate_ledger(ledger: object) -> dict[str, Any]:
    data = _require_dict(ledger, "ledger")
    _require_exact_keys(data, LEDGER_KEYS, "ledger")
    schema_version = data["schema_version"]
    if not _is_number(schema_version) or int(schema_version) != SCHEMA_VERSION or float(schema_version) != int(schema_version):
        raise LedgerInvalidError(f"ledger schema_version must be {SCHEMA_VERSION}, got {schema_version!r}")
    revision = data["revision"]
    if not _is_number(revision) or int(revision) != revision or int(revision) < 0:
        raise LedgerInvalidError("ledger revision must be a non-negative integer")
    reservations_raw = _require_dict(data["reservations"], "reservations")
    if len(reservations_raw) > MAX_RESERVATIONS:
        raise LedgerInvalidError(f"ledger carries more than {MAX_RESERVATIONS} reservations")
    reservations: dict[str, Any] = {}
    for key, value in reservations_raw.items():
        _require_id(key, f"reservations key {key!r}")
        reservations[key] = _validate_reservation(key, value)
    unmatched_raw = _require_dict(data["unmatched"], "unmatched")
    if len(unmatched_raw) > MAX_UNMATCHED:
        raise LedgerInvalidError(f"ledger carries more than {MAX_UNMATCHED} unmatched records")
    unmatched: dict[str, Any] = {}
    for key, value in unmatched_raw.items():
        _require_record_id(key, f"unmatched key {key!r}")
        unmatched[key] = _validate_unmatched(key, value)
    return {
        "schema_version": SCHEMA_VERSION,
        "revision": int(revision),
        "reservations": reservations,
        "unmatched": unmatched,
    }


def initial_ledger() -> dict[str, Any]:
    return {"schema_version": SCHEMA_VERSION, "revision": 0, "reservations": {}, "unmatched": {}}


def parse_ledger_text(text: str, *, source: str = "ledger") -> dict[str, Any]:
    try:
        data = json.loads(text, object_pairs_hook=_reject_duplicate_keys, parse_constant=_reject_constant)
    except LedgerInvalidError:
        raise
    except json.JSONDecodeError as exc:
        raise LedgerInvalidError(f"{source} is not valid JSON: {exc}") from exc
    return validate_ledger(data)


def serialize_ledger(ledger: Mapping[str, Any]) -> bytes:
    validated = validate_ledger(dict(ledger))
    text = json.dumps(validated, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return (text + "\n").encode("utf-8")


def _require_rate_consistent(runner_minutes: float, cost_usd: float, rate: float, runner_field: str, cost_field: str) -> None:
    expected = runner_minutes * rate
    if not math.isclose(expected, cost_usd, rel_tol=0.0, abs_tol=RATE_CONSISTENCY_TOLERANCE):
        raise LedgerConfigError(f"config.{cost_field} must equal config.{runner_field} * config.runner_usd_per_minute ({cost_usd!r} != {expected!r})")


def validate_config(raw: object) -> dict[str, Any]:
    try:
        data = _require_dict(raw, "config")
        _require_exact_keys(data, CONFIG_KEYS, "config")
        if data["schema_version"] != SCHEMA_VERSION:
            raise LedgerConfigError(f"config schema_version must be {SCHEMA_VERSION}")
        window_hours = _require_number(data["window_hours"], "config.window_hours", positive=True)
        if window_hours > MAX_WINDOW_HOURS:
            raise LedgerConfigError(f"config.window_hours exceeds {MAX_WINDOW_HOURS}")
        max_runner = _require_number(data["max_runner_minutes"], "config.max_runner_minutes", positive=True)
        warn_runner = _require_number(data["warn_runner_minutes"], "config.warn_runner_minutes")
        if warn_runner > max_runner:
            raise LedgerConfigError("config.warn_runner_minutes must not exceed config.max_runner_minutes")
        max_cost = _require_number(data["max_cost_usd"], "config.max_cost_usd", positive=True)
        warn_cost = _require_number(data["warn_cost_usd"], "config.warn_cost_usd")
        if warn_cost > max_cost:
            raise LedgerConfigError("config.warn_cost_usd must not exceed config.max_cost_usd")
        validation_warn_runner = _require_number(data["validation_warn_runner_minutes"], "config.validation_warn_runner_minutes")
        validation_max_runner = _require_number(data["validation_max_runner_minutes"], "config.validation_max_runner_minutes", positive=True)
        if validation_warn_runner > validation_max_runner:
            raise LedgerConfigError("config.validation_warn_runner_minutes must not exceed config.validation_max_runner_minutes")
        validation_warn_cost = _require_number(data["validation_warn_cost_usd"], "config.validation_warn_cost_usd")
        validation_max_cost = _require_number(data["validation_max_cost_usd"], "config.validation_max_cost_usd", positive=True)
        if validation_warn_cost > validation_max_cost:
            raise LedgerConfigError("config.validation_warn_cost_usd must not exceed config.validation_max_cost_usd")
        rate = _require_number(data["runner_usd_per_minute"], "config.runner_usd_per_minute", positive=True)
        _require_rate_consistent(max_runner, max_cost, rate, "max_runner_minutes", "max_cost_usd")
        _require_rate_consistent(warn_runner, warn_cost, rate, "warn_runner_minutes", "warn_cost_usd")
        _require_rate_consistent(validation_max_runner, validation_max_cost, rate, "validation_max_runner_minutes", "validation_max_cost_usd")
        _require_rate_consistent(validation_warn_runner, validation_warn_cost, rate, "validation_warn_runner_minutes", "validation_warn_cost_usd")
        orphan_minutes = _require_number(data["orphan_after_minutes"], "config.orphan_after_minutes", positive=True)
        orphan_release_minutes = _require_number(data["orphan_release_after_minutes"], "config.orphan_release_after_minutes", positive=True)
        if orphan_release_minutes < orphan_minutes:
            raise LedgerConfigError("config.orphan_release_after_minutes must not be less than config.orphan_after_minutes")
        worst_raw = _require_dict(data["worst_case"], "config.worst_case")
        _require_exact_keys(worst_raw, DISPATCH_KINDS, "config.worst_case")
        worst: dict[str, dict[str, float]] = {}
        for kind in sorted(DISPATCH_KINDS):
            vector = validate_cost_vector(worst_raw[kind], f"config.worst_case.{kind}")
            if not _vector_positive(vector):
                raise LedgerConfigError(f"config.worst_case.{kind} must reserve a positive amount")
            worst[kind] = vector
    except LedgerConfigError:
        raise
    except LedgerInvalidError as exc:
        raise LedgerConfigError(f"invalid ledger config: {exc}") from exc
    return {
        "schema_version": SCHEMA_VERSION,
        "window_hours": window_hours,
        "max_runner_minutes": max_runner,
        "warn_runner_minutes": warn_runner,
        "max_cost_usd": max_cost,
        "warn_cost_usd": warn_cost,
        "validation_warn_runner_minutes": validation_warn_runner,
        "validation_warn_cost_usd": validation_warn_cost,
        "validation_max_runner_minutes": validation_max_runner,
        "validation_max_cost_usd": validation_max_cost,
        "runner_usd_per_minute": rate,
        "orphan_after_minutes": orphan_minutes,
        "orphan_release_after_minutes": orphan_release_minutes,
        "worst_case": worst,
    }


def parse_config_text(text: str, *, source: str = "config") -> dict[str, Any]:
    try:
        raw = json.loads(text, object_pairs_hook=_reject_duplicate_keys, parse_constant=_reject_constant)
    except LedgerInvalidError as exc:
        raise LedgerConfigError(f"{source} is not valid JSON: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise LedgerConfigError(f"{source} is not valid JSON: {exc}") from exc
    return validate_config(raw)


# ---------------------------------------------------------------------------
# Transitions
# ---------------------------------------------------------------------------


def _apply_transition(state: dict[str, Any], operation: Callable[[dict[str, Any]], dict[str, Any]]) -> dict[str, Any]:
    """Apply one transition to a copy; leave ``state`` untouched on any error."""
    validate_ledger(state)
    working = copy.deepcopy(state)
    result = operation(working)
    if bool(result.get("changed")):
        working["revision"] = int(working["revision"]) + 1
    validate_ledger(working)
    if bool(result.get("changed")):
        state.clear()
        state.update(working)
    return result


def accounting_state_problems(state: Mapping[str, Any]) -> list[str]:
    """Return accounting-unknown problems that must block new reservations."""
    validated = validate_ledger(dict(state))
    problems: list[str] = []
    for record_id, entry in sorted(validated["unmatched"].items()):
        problems.append(f"unmatched observed record {record_id!r} ({entry['source']}/{entry['reference']}) has no matching reservation")
    return problems


def _require_accounting_known(state: Mapping[str, Any]) -> None:
    problems = accounting_state_problems(state)
    if problems:
        raise LedgerAccountingUnknownError("accounting state is unknown: " + "; ".join(problems))


def _effective_reservation_charge(reservation: Mapping[str, Any]) -> dict[str, float]:
    if reservation["status"] == STATUS_SETTLED:
        return cast("dict[str, float]", dict(reservation["actual"]))
    charge: dict[str, float] = dict(reservation["worst_case"])
    for evidence in reservation["evidence"]:
        charge = _vector_max(charge, _observation_cost(evidence))
    return charge


def current_consumption(state: Mapping[str, Any], *, now: datetime, config: Mapping[str, Any]) -> dict[str, Any]:
    """Spend committed/consumed in the rolling window.

    Active holds (``reserved`` and unreleased ``orphan`` reservations) count
    their worst-case charge; settled charges count when their ``settled_at`` is
    inside the window. A ``released`` orphan contributes nothing to active
    projections: its bounded hold was reimbursed and its actual usage is
    unknown (never guessed). Unmatched observed records still count when in
    the window and continue to block new reservations.
    """
    validated = validate_ledger(dict(state))
    current = _normalise_now(now)
    window_start = current - timedelta(hours=float(config["window_hours"]))
    totals = zero_cost_vector()
    active_reservations = 0
    settled_in_window = 0
    released_orphans = 0
    unmatched_in_window = 0
    for reservation in validated["reservations"].values():
        status = reservation["status"]
        if status == STATUS_SETTLED:
            settled_at = _require_timestamp(reservation["settled_at"], "settled_at")
            if settled_at >= window_start:
                totals = _vector_add(totals, reservation["actual"])
                settled_in_window += 1
        elif status == STATUS_RELEASED:
            released_orphans += 1
        else:
            totals = _vector_add(totals, _effective_reservation_charge(reservation))
            active_reservations += 1
    for entry in validated["unmatched"].values():
        observed_at = _require_timestamp(entry["observed_at"], "unmatched.observed_at")
        if observed_at >= window_start:
            totals = _vector_add(totals, _observation_cost(entry))
            unmatched_in_window += 1
    return {
        "runner_minutes": totals["runner_minutes"],
        "sandbox_usd": totals["sandbox_usd"],
        "model_usd": totals["model_usd"],
        "cost_usd": _cost_usd(totals, float(config["runner_usd_per_minute"])),
        "active_reservations": active_reservations,
        "settled_in_window": settled_in_window,
        "released_orphans": released_orphans,
        "unmatched_in_window": unmatched_in_window,
    }


def strictest_verdict(verdicts: Iterable[str]) -> str:
    """Precedence is ok < warn < block < unknown (unknown always wins)."""
    worst_index = 0
    for verdict in verdicts:
        if verdict not in VERDICT_PRECEDENCE:
            raise LedgerInvalidError(f"unrecognised threshold verdict {verdict!r}")
        worst_index = max(worst_index, VERDICT_PRECEDENCE.index(verdict))
    return VERDICT_PRECEDENCE[worst_index]


def _budget_limits(config: Mapping[str, Any], kind: str | None) -> tuple[str, dict[str, Any], dict[str, str]]:
    if kind is not None and kind not in DISPATCH_KINDS:
        raise LedgerInvalidError(f"cannot evaluate budget for unknown kind {kind!r}")
    if kind == KIND_VALIDATION:
        keys = {
            "max_runner_minutes": "validation_max_runner_minutes",
            "warn_runner_minutes": "validation_warn_runner_minutes",
            "max_cost_usd": "validation_max_cost_usd",
            "warn_cost_usd": "validation_warn_cost_usd",
        }
        return "validation", {name: float(config[config_key]) for name, config_key in keys.items()}, keys
    keys = {
        "max_runner_minutes": "max_runner_minutes",
        "warn_runner_minutes": "warn_runner_minutes",
        "max_cost_usd": "max_cost_usd",
        "warn_cost_usd": "warn_cost_usd",
    }
    return "optional", {name: float(config[config_key]) for name, config_key in keys.items()}, keys


def evaluate_budget(
    state: Mapping[str, Any],
    proposed: Mapping[str, Any],
    *,
    now: datetime,
    config: Mapping[str, Any],
    kind: str | None = None,
) -> dict[str, Any]:
    """Evaluate projected rolling-window spend against the thresholds for ``kind``.

    Validation uses the validation warn and hard safety-ceiling thresholds so
    required work between the two reserves with a warning instead of refusing.
    Optional repair/diagnostic work uses the optional warn/max thresholds.
    ``kind=None`` (the legacy batch-isolation adapter) evaluates against the
    optional thresholds because it proposes diagnostic work.

    Strictest verdict wins: block beats warn, and unknown (checked by callers via
    :func:`_require_accounting_known` before reserve) beats everything.
    """
    validated = validate_ledger(dict(state))
    validation_config = validate_config(dict(config))
    vector = validate_cost_vector(dict(proposed), "proposed")
    consumption = current_consumption(validated, now=now, config=validation_config)
    projected_vector = _vector_add(consumption, vector)
    projected_cost = float(consumption["cost_usd"]) + _cost_usd(vector, float(validation_config["runner_usd_per_minute"]))
    budget_scope, limits, keys = _budget_limits(validation_config, kind)
    findings: list[tuple[str, str]] = []
    if projected_vector["runner_minutes"] > limits["max_runner_minutes"]:
        findings.append(
            (
                VERDICT_BLOCK,
                f"projected runner minutes {projected_vector['runner_minutes']:.3f} exceed {keys['max_runner_minutes']} {limits['max_runner_minutes']:.3f}",
            )
        )
    elif projected_vector["runner_minutes"] >= limits["warn_runner_minutes"]:
        findings.append(
            (
                VERDICT_WARN,
                f"projected runner minutes {projected_vector['runner_minutes']:.3f} reached warn threshold {keys['warn_runner_minutes']} {limits['warn_runner_minutes']:.3f}",
            )
        )
    if projected_cost > limits["max_cost_usd"]:
        findings.append(
            (
                VERDICT_BLOCK,
                f"projected cost USD {projected_cost:.4f} exceed {keys['max_cost_usd']} {limits['max_cost_usd']:.4f}",
            )
        )
    elif projected_cost >= limits["warn_cost_usd"]:
        findings.append(
            (
                VERDICT_WARN,
                f"projected cost USD {projected_cost:.4f} reached warn threshold {keys['warn_cost_usd']} {limits['warn_cost_usd']:.4f}",
            )
        )
    verdict = strictest_verdict([severity for severity, _ in findings])
    return {
        "verdict": verdict,
        "reasons": [reason for _, reason in findings],
        "budget": budget_scope,
        "projected": {
            "runner_minutes": projected_vector["runner_minutes"],
            "sandbox_usd": projected_vector["sandbox_usd"],
            "model_usd": projected_vector["model_usd"],
            "cost_usd": projected_cost,
        },
        "consumption": consumption,
        "limits": limits,
    }


def reserve_cost(
    state: dict[str, Any],
    reservation_id: str,
    kind: str,
    worst_case: Mapping[str, Any],
    *,
    now: datetime,
    config: Mapping[str, Any],
    dispatch_ref: str | None = None,
) -> dict[str, Any]:
    """Atomically reserve worst-case cost BEFORE dispatching work."""
    reservation_id = _require_id(reservation_id, "reservation_id")
    if kind not in DISPATCH_KINDS:
        raise LedgerInvalidError(f"cannot reserve unknown kind {kind!r}")
    vector = validate_cost_vector(dict(worst_case), "worst_case")
    if not _vector_positive(vector):
        raise LedgerInvalidError("worst_case must reserve a positive amount")
    if dispatch_ref is not None:
        dispatch_ref = _require_str(dispatch_ref, "dispatch_ref", max_length=MAX_REFERENCE_LENGTH)
    current = _normalise_now(now)
    validated_config = validate_config(dict(config))

    def operation(working: dict[str, Any]) -> dict[str, Any]:
        _require_accounting_known(working)
        existing = working["reservations"].get(reservation_id)
        if existing is not None:
            same = existing["kind"] == kind
            same = same and _vectors_close(existing["worst_case"], vector)
            same = same and existing["dispatch_ref"] == dispatch_ref
            if not same:
                raise LedgerStateError(f"reservation {reservation_id!r} already exists with different content")
            return {
                "changed": False,
                "reservation_id": reservation_id,
                "status": existing["status"],
                "verdict": VERDICT_OK,
                "reasons": ["reservation already exists"],
            }
        if len(working["reservations"]) >= MAX_RESERVATIONS:
            raise LedgerStateError(f"ledger already holds the maximum {MAX_RESERVATIONS} reservations")
        budget = evaluate_budget(working, vector, now=current, config=validated_config, kind=kind)
        if budget["verdict"] == VERDICT_BLOCK:
            raise LedgerBudgetError(f"reservation {reservation_id!r} refused: " + "; ".join(budget["reasons"]))
        working["reservations"][reservation_id] = {
            "reservation_id": reservation_id,
            "kind": kind,
            "status": STATUS_RESERVED,
            "created_at": _iso(current),
            "dispatch_ref": dispatch_ref,
            "worst_case": vector,
            "actual": None,
            "observed_state": None,
            "settled_at": None,
            "released": None,
            "evidence": [],
            "reason": "",
        }
        return {
            "changed": True,
            "reservation_id": reservation_id,
            "status": STATUS_RESERVED,
            "verdict": budget["verdict"],
            "budget": budget["budget"],
            "reasons": budget["reasons"],
            "projected": budget["projected"],
        }

    return _apply_transition(state, operation)


def _settle_impl(working: dict[str, Any], reservation_id: str, observation: Mapping[str, Any]) -> dict[str, Any]:
    reservation = working["reservations"].get(reservation_id)
    if reservation is None:
        raise LedgerStateError(f"unknown reservation {reservation_id!r}")
    if observation in reservation["evidence"]:
        return {
            "changed": False,
            "reservation_id": reservation_id,
            "status": reservation["status"],
            "released": reservation["released"] if reservation["released"] is not None else zero_cost_vector(),
            "actual": reservation["actual"],
        }
    if reservation["status"] == STATUS_SETTLED:
        raise LedgerStateError(f"reservation {reservation_id!r} is already settled with different evidence")
    if len(reservation["evidence"]) >= MAX_EVIDENCE:
        raise LedgerStateError(f"reservation {reservation_id!r} already holds the maximum {MAX_EVIDENCE} evidence records")
    prior_status = reservation["status"]
    reservation["evidence"].append(dict(observation))
    if not observation["terminal"]:
        return {
            "changed": True,
            "reservation_id": reservation_id,
            "status": reservation["status"],
            "released": zero_cost_vector(),
            "actual": None,
            "provisional": True,
        }
    actual = _observation_cost(observation)
    released = _vector_release(reservation["worst_case"], actual)
    reservation["status"] = STATUS_SETTLED
    reservation["actual"] = actual
    reservation["observed_state"] = observation["observed_state"]
    reservation["settled_at"] = observation["observed_at"]
    reservation["released"] = released
    reservation["reason"] = "settled from late observation after orphan release" if prior_status == STATUS_RELEASED else ""
    return {
        "changed": True,
        "reservation_id": reservation_id,
        "status": STATUS_SETTLED,
        "observed_state": observation["observed_state"],
        "released": released,
        "actual": actual,
    }


def settle_reservation(state: dict[str, Any], reservation_id: str, observation: Mapping[str, Any]) -> dict[str, Any]:
    """Settle one reservation from a provider/GitHub observation (idempotent)."""
    reservation_id = _require_id(reservation_id, "reservation_id")
    validated = validate_observation(dict(observation), "observation", allow_record_keys=True)
    observation_clean = {key: validated[key] for key in OBSERVATION_REQUIRED_KEYS | OBSERVATION_OPTIONAL_KEYS}
    return _apply_transition(state, lambda working: _settle_impl(working, reservation_id, observation_clean))


def _validate_record(value: object, index: int) -> dict[str, Any]:
    field = f"records[{index}]"
    data = _require_dict(value, field)
    required = OBSERVATION_REQUIRED_KEYS | frozenset({"record_id"})
    _require_exact_keys(data, required, field, optional=OBSERVATION_OPTIONAL_KEYS | frozenset({"reservation_id", "dispatch_ref"}))
    record_id = _require_record_id(data["record_id"], f"{field}.record_id")
    observation = validate_observation(data, field, allow_record_keys=True)
    reservation_id_raw = data.get("reservation_id")
    reservation_id = None if reservation_id_raw is None else _require_id(reservation_id_raw, f"{field}.reservation_id")
    dispatch_ref_raw = data.get("dispatch_ref")
    dispatch_ref = None if dispatch_ref_raw is None else _require_str(dispatch_ref_raw, f"{field}.dispatch_ref", max_length=MAX_REFERENCE_LENGTH)
    observation_clean = {key: observation[key] for key in OBSERVATION_REQUIRED_KEYS | OBSERVATION_OPTIONAL_KEYS}
    return {
        "record_id": record_id,
        "reservation_id": reservation_id,
        "dispatch_ref": dispatch_ref,
        "observation": observation_clean,
    }


def _match_reservation(working: Mapping[str, Any], record: Mapping[str, Any]) -> str | None:
    reservation_id = record["reservation_id"]
    if reservation_id is not None:
        return reservation_id if reservation_id in working["reservations"] else None
    dispatch_ref = record["dispatch_ref"]
    if dispatch_ref:
        matches = [str(key) for key, reservation in working["reservations"].items() if reservation["dispatch_ref"] == dispatch_ref]
        if len(matches) == 1:
            return matches[0]
        return None
    return None


def _unmatched_observation_reason(record: Mapping[str, Any]) -> str:
    if record["reservation_id"] is not None:
        return f"reservation {record['reservation_id']!r} does not exist"
    if record["dispatch_ref"]:
        return f"dispatch_ref {record['dispatch_ref']!r} did not match exactly one reservation"
    return "record names neither reservation_id nor dispatch_ref"


def _add_unmatched_record(
    working: dict[str, Any],
    record: Mapping[str, Any],
    observation: Mapping[str, Any],
) -> bool:
    """Record an unmatched observation; return False when it already matches."""
    record_id = record["record_id"]
    existing_unmatched = working["unmatched"].get(record_id)
    if existing_unmatched is not None:
        previous = {key: existing_unmatched[key] for key in OBSERVATION_REQUIRED_KEYS | OBSERVATION_OPTIONAL_KEYS}
        if previous == observation:
            return False
        raise LedgerStateError(f"unmatched record {record_id!r} conflicts with the recorded observation")
    if len(working["unmatched"]) >= MAX_UNMATCHED:
        raise LedgerStateError(f"ledger already holds the maximum {MAX_UNMATCHED} unmatched records")
    working["unmatched"][record_id] = {**observation, "reason": _unmatched_observation_reason(record)}
    return True


def _orphan_stale_reservations(
    working: dict[str, Any],
    current: datetime,
    validated_config: Mapping[str, Any],
) -> list[str]:
    orphaned: list[str] = []
    threshold = timedelta(minutes=float(validated_config["orphan_after_minutes"]))
    for reservation_id in sorted(working["reservations"]):
        reservation = working["reservations"][reservation_id]
        if reservation["status"] != STATUS_RESERVED:
            continue
        created_at = _require_timestamp(reservation["created_at"], "created_at")
        if current - created_at >= threshold:
            reservation["status"] = STATUS_ORPHAN
            reservation["reason"] = f"orphan: no terminal provider/GitHub record after {validated_config['orphan_after_minutes']:.0f} minutes; worst-case hold kept, nothing released"
            orphaned.append(reservation_id)
    return orphaned


def _release_stale_orphans(
    working: dict[str, Any],
    current: datetime,
    validated_config: Mapping[str, Any],
) -> list[str]:
    """Release orphan holds older than the bounded release age.

    Release is a terminal, auditable state: the worst-case hold is removed from
    active projections, ``actual`` stays null because the true usage is unknown,
    and the reason records why the hold was released. A late terminal
    observation can still settle the reservation afterwards.
    """
    released: list[str] = []
    release_minutes = float(validated_config["orphan_release_after_minutes"])
    threshold = timedelta(minutes=release_minutes)
    for reservation_id in sorted(working["reservations"]):
        reservation = working["reservations"][reservation_id]
        if reservation["status"] != STATUS_ORPHAN:
            continue
        if any(observation["terminal"] for observation in reservation["evidence"]):
            raise LedgerStateError(f"orphan reservation {reservation_id!r} carries terminal evidence; it must be settled, not released")
        created_at = _require_timestamp(reservation["created_at"], "created_at")
        if current - created_at >= threshold:
            reservation["status"] = STATUS_RELEASED
            reservation["released"] = dict(reservation["worst_case"])
            reservation["reason"] = f"released orphan: no terminal provider/GitHub record after {release_minutes:.0f} minutes; worst-case hold removed from active projections, actual usage remains unknown"
            released.append(reservation_id)
    return released


def _reconcile_operation(
    working: dict[str, Any],
    *,
    parsed: Sequence[Mapping[str, Any]],
    current: datetime,
    validated_config: Mapping[str, Any],
) -> dict[str, Any]:
    changed = False
    settled: list[str] = []
    unmatched_added: list[str] = []
    for record in parsed:
        observation = record["observation"]
        target = _match_reservation(working, record)
        if target is None:
            if _add_unmatched_record(working, record, observation):
                unmatched_added.append(record["record_id"])
                changed = True
            continue
        result = _settle_impl(working, target, observation)
        if result["changed"]:
            changed = True
            if result["status"] == STATUS_SETTLED:
                settled.append(target)
    orphaned = _orphan_stale_reservations(working, current, validated_config)
    if orphaned:
        changed = True
    released = _release_stale_orphans(working, current, validated_config)
    if released:
        changed = True
    return {
        "changed": changed,
        "settled": settled,
        "orphaned": orphaned,
        "released": released,
        "unmatched_added": unmatched_added,
        "unmatched": sorted(working["unmatched"].keys()),
        "blocked": bool(working["unmatched"]),
    }


def reconcile_ledger(
    state: dict[str, Any],
    *,
    records: Sequence[Mapping[str, Any]],
    now: datetime,
    config: Mapping[str, Any],
) -> dict[str, Any]:
    """Apply provider/GitHub observation records, orphan stale holds and release aged orphans.

    Unmatched records are recorded (never dropped) and make the accounting state
    unknown so later reservations fail closed. Stale reservations become
    ``orphan`` and first keep their full worst-case hold. An orphan older than
    ``orphan_release_after_minutes`` with no terminal observation moves to the
    terminal ``released`` state: the hold leaves active projections while
    ``actual`` remains null (unknown). A late terminal observation still settles
    a released reservation and records its evidence and actual charge.
    """
    if not isinstance(records, Sequence) or isinstance(records, (str, bytes)):
        raise LedgerInvalidError("records must be a sequence of observation records")
    validated_config = validate_config(dict(config))
    parsed = [_validate_record(item, index) for index, item in enumerate(records)]
    current = _normalise_now(now)

    def operation(working: dict[str, Any]) -> dict[str, Any]:
        return _reconcile_operation(working, parsed=parsed, current=current, validated_config=validated_config)

    return _apply_transition(state, operation)


def resolve_unmatched(
    state: dict[str, Any],
    record_id: str,
    *,
    confirmed: bool,
    reason: str,
    now: datetime,
) -> dict[str, Any]:
    """Explicitly absorb an unmatched observed record after human confirmation.

    Converts the observed actual cost into a synthetic settled reservation so it
    counts against the rolling budget and clears the blocking unknown marker.
    """
    if confirmed is not True:
        raise LedgerStateError("resolving an unmatched observed record requires confirmed=True")
    record_id = _require_record_id(record_id, "record_id")
    reason = _require_str(reason, "reason", max_length=MAX_REASON_LENGTH)
    current = _normalise_now(now)

    def operation(working: dict[str, Any]) -> dict[str, Any]:
        entry = working["unmatched"].get(record_id)
        if entry is None:
            raise LedgerStateError(f"unknown unmatched record {record_id!r}")
        if not entry["terminal"]:
            raise LedgerStateError(f"unmatched record {record_id!r} is not terminal; observations are still incomplete")
        synthetic_id = f"unmatched:{record_id}"
        reservation_id = _require_id(synthetic_id, "synthetic reservation id")
        if reservation_id in working["reservations"]:
            raise LedgerStateError(f"synthetic reservation {reservation_id!r} already exists")
        actual = _observation_cost(entry)
        observation = {key: entry[key] for key in OBSERVATION_REQUIRED_KEYS | OBSERVATION_OPTIONAL_KEYS}
        observation["confirmed"] = True
        working["unmatched"].pop(record_id)
        working["reservations"][reservation_id] = {
            "reservation_id": reservation_id,
            "kind": KIND_UNMATCHED,
            "status": STATUS_SETTLED,
            "created_at": entry["observed_at"],
            "dispatch_ref": None,
            "worst_case": dict(actual),
            "actual": dict(actual),
            "observed_state": entry["observed_state"],
            "settled_at": _iso(current),
            "released": zero_cost_vector(),
            "evidence": [observation],
            "reason": f"resolved unmatched record {record_id}: {reason}",
        }
        return {"changed": True, "record_id": record_id, "reservation_id": reservation_id, "status": STATUS_SETTLED}

    return _apply_transition(state, operation)


# ---------------------------------------------------------------------------
# GitHub run observations
# ---------------------------------------------------------------------------


def _flag(value: object, field: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("true", "1", "yes"):
            return True
        if lowered in ("", "false", "0", "no"):
            return False
    raise LedgerInvalidError(f"{field} must be a boolean flag, got {value!r}")


_NON_OBJECT_JOB_MESSAGE = "jobs payload contains a non-object job"


def _append_job_list(raw: Sequence[object], jobs: list[dict[str, Any]]) -> None:
    for item in raw:
        if not isinstance(item, dict):
            raise LedgerInvalidError(_NON_OBJECT_JOB_MESSAGE)
        jobs.append(cast(dict[str, Any], item))


def _append_jobs_page(page: object, jobs: list[dict[str, Any]]) -> None:
    if isinstance(page, Mapping):
        raw = page.get("jobs")
        if isinstance(raw, list):
            _append_job_list(raw, jobs)
    elif isinstance(page, list):
        _append_job_list(page, jobs)


def _flatten_jobs_payload(payload: object) -> list[dict[str, Any]]:
    jobs: list[dict[str, Any]] = []
    if isinstance(payload, Mapping):
        raw = payload.get("jobs")
        if isinstance(raw, list):
            _append_job_list(raw, jobs)
        return jobs
    if isinstance(payload, list):
        for page in payload:
            _append_jobs_page(page, jobs)
    return jobs


def _job_minutes(job: Mapping[str, Any]) -> float:
    if str(job.get("conclusion") or "").lower() == "skipped" or str(job.get("status") or "").lower() == "skipped":
        return 0.0
    started = job.get("started_at")
    completed = job.get("completed_at")
    name = job.get("name") or "<unnamed>"
    if not started or not completed:
        raise LedgerStateError(f"validation job {name!r} has incomplete timing; runner minutes are unknown")
    start_dt = _require_timestamp(started, f"job {name}.started_at")
    end_dt = _require_timestamp(completed, f"job {name}.completed_at")
    seconds = (end_dt - start_dt).total_seconds()
    if seconds < 0:
        raise LedgerStateError(f"validation job {name!r} has completed_at before started_at")
    return seconds / 60.0


def _validation_jobs(jobs: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    selected: list[Mapping[str, Any]] = []
    for job in jobs:
        name = str(job.get("name") or "")
        workflow_name = str(job.get("workflow_name") or "")
        if name.startswith("Validation:") or workflow_name == "Merge train: validate":
            selected.append(job)
    return selected


def build_run_observations(
    jobs_payload: object,
    *,
    run_id: str,
    run_attempt: str,
    validation_reserved: object,
    validation_reservation_id: str,
    validation_result: str,
    repair_reserved: object,
    repair_reservation_id: str,
    repair_delivered: object,
    diagnostic_reserved: object,
    diagnostic_reservation_id: str,
    diagnostic_delivered: object,
    observed_at: datetime,
) -> list[dict[str, Any]]:
    """Build observation records for one merge-queue run from GitHub data.

    Validation actuals are the GitHub runner minutes of the run's validation
    jobs (a terminal validation result requires measured timings; missing
    timings fail closed). Repair/diagnostic reservations whose dispatch was
    confirmed undelivered settle as ``not_dispatched``; a delivered dispatch
    stays held for a provider record.
    """
    observed = _iso(observed_at)
    run_id = _require_str(run_id, "run_id", max_length=64)
    run_attempt = _require_str(run_attempt, "run_attempt", max_length=16)
    records: list[dict[str, Any]] = []
    if _flag(validation_reserved, "validation_reserved"):
        reservation_id = _require_id(validation_reservation_id, "validation_reservation_id")
        result = (validation_result or "").strip().lower()
        state_map = {
            "success": OBS_COMPLETE,
            "failure": OBS_FAILED,
            "timed_out": OBS_FAILED,
            "cancelled": OBS_CANCELLED,
            "skipped": OBS_NOT_DISPATCHED,
            "": OBS_NOT_DISPATCHED,
        }
        if result not in state_map:
            raise LedgerStateError(f"validation result {validation_result!r} is unknown; refusing to guess spend")
        state = state_map[result]
        runner_minutes = 0.0
        if state != OBS_NOT_DISPATCHED:
            jobs = _validation_jobs(_flatten_jobs_payload(jobs_payload))
            if not jobs:
                raise LedgerStateError("validation succeeded/failed but no validation jobs were readable; runner minutes are unknown")
            runner_minutes = round(sum(_job_minutes(job) for job in jobs), 6)
        records.append(
            {
                "record_id": f"run-{run_id}-{run_attempt}-validation",
                "reservation_id": reservation_id,
                "source": SOURCE_GITHUB,
                "reference": f"run/{run_id}/attempt/{run_attempt}/validation",
                "observed_at": observed,
                "observed_state": state,
                "terminal": True,
                "runner_minutes": runner_minutes,
                "sandbox_usd": 0.0,
                "model_usd": 0.0,
                "confirmed": False,
            }
        )
    for kind, reserved, reservation_id_raw, delivered, label in (
        (KIND_REPAIR, repair_reserved, repair_reservation_id, repair_delivered, "repair"),
        (KIND_DIAGNOSTIC, diagnostic_reserved, diagnostic_reservation_id, diagnostic_delivered, "diagnostic"),
    ):
        if not _flag(reserved, f"{kind}_reserved"):
            continue
        reservation_id = _require_id(reservation_id_raw, f"{kind}_reservation_id")
        if _flag(delivered, f"{kind}_delivered"):
            continue
        records.append(
            {
                "record_id": f"run-{run_id}-{run_attempt}-{label}",
                "reservation_id": reservation_id,
                "source": SOURCE_WORKFLOW,
                "reference": f"run/{run_id}/attempt/{run_attempt}/{label}-not-delivered",
                "observed_at": observed,
                "observed_state": OBS_NOT_DISPATCHED,
                "terminal": True,
                "runner_minutes": 0.0,
                "sandbox_usd": 0.0,
                "model_usd": 0.0,
                "confirmed": True,
            }
        )
    return records


# ---------------------------------------------------------------------------
# Bounded file I/O and git-backed durable state branch
# ---------------------------------------------------------------------------


def _read_bounded_bytes(path: Path, *, max_bytes: int, label: str) -> bytes:
    try:
        with path.open("rb") as handle:
            raw = handle.read(max_bytes + 1)
    except FileNotFoundError as exc:
        raise LedgerStateError(f"{label} not found: {path}") from exc
    except OSError as exc:
        raise LedgerStateError(f"could not read {label} {path}: {exc}") from exc
    if len(raw) > max_bytes:
        raise LedgerStateError(f"{label} exceeds the maximum size {max_bytes} bytes")
    return raw


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    parent = path.parent
    parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(parent))
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        temp_path.replace(path)
    except BaseException:
        with contextlib.suppress(OSError):
            temp_path.unlink()
        raise


def load_ledger(path: str | Path, *, missing_ok: bool = False) -> dict[str, Any]:
    file_path = Path(path)
    if missing_ok and not file_path.exists():
        return initial_ledger()
    raw = _read_bounded_bytes(file_path, max_bytes=MAX_STATE_BYTES, label="merge-cost ledger")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise LedgerInvalidError(f"merge-cost ledger {file_path} is not UTF-8: {exc}") from exc
    return parse_ledger_text(text, source=str(file_path))


def save_ledger(path: str | Path, ledger: Mapping[str, Any]) -> None:
    _atomic_write_bytes(Path(path), serialize_ledger(ledger))


def load_config(path: str | Path) -> dict[str, Any]:
    try:
        raw = _read_bounded_bytes(Path(path), max_bytes=MAX_CONFIG_BYTES, label="merge-cost config")
    except LedgerStateError as exc:
        raise LedgerConfigError(str(exc)) from exc
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise LedgerConfigError(f"merge-cost config {path} is not UTF-8: {exc}") from exc
    return parse_config_text(text, source=str(path))


def parse_records_file(path: str | Path | None) -> list[dict[str, Any]]:
    if path is None or str(path) == "":
        return []
    raw = _read_bounded_bytes(Path(path), max_bytes=MAX_RECORDS_BYTES, label="observation records")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise LedgerInvalidError(f"observation records {path} are not UTF-8: {exc}") from exc
    try:
        payload = json.loads(text, object_pairs_hook=_reject_duplicate_keys, parse_constant=_reject_constant)
    except LedgerInvalidError:
        raise
    except json.JSONDecodeError as exc:
        raise LedgerInvalidError(f"observation records {path} are not valid JSON: {exc}") from exc
    records = payload.get("records") if isinstance(payload, Mapping) else payload
    if not isinstance(records, list):
        raise LedgerInvalidError("observation records must be a list or an object with a 'records' list")
    return records


class FileLock:
    """Exclusive process lock on a sibling lock file (single writer)."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._fd: int | None = None

    def __enter__(self) -> Self:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fd = os.open(str(self.path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            if os.name == "nt":
                msvcrt = importlib.import_module("msvcrt")
                if os.fstat(self._fd).st_size == 0:
                    os.write(self._fd, b"\0")
                os.lseek(self._fd, 0, os.SEEK_SET)
                msvcrt.locking(self._fd, msvcrt.LK_LOCK, 1)
            else:
                fcntl = importlib.import_module("fcntl")
                fcntl.flock(self._fd, fcntl.LOCK_EX)
        except Exception:
            os.close(self._fd)
            self._fd = None
            raise
        return self

    def __exit__(self, _exc_type: object, _exc: object, _tb: object) -> None:
        if self._fd is None:
            return
        try:
            if os.name == "nt":
                msvcrt = importlib.import_module("msvcrt")
                os.lseek(self._fd, 0, os.SEEK_SET)
                msvcrt.locking(self._fd, msvcrt.LK_UNLCK, 1)
            else:
                fcntl = importlib.import_module("fcntl")
                fcntl.flock(self._fd, fcntl.LOCK_UN)
        finally:
            os.close(self._fd)
            self._fd = None


def _lock_path_for(path: str | Path) -> Path:
    return Path(str(path) + ".lock")


def _validate_git_ref_name(value: str, field: str) -> str:
    if not isinstance(value, str) or not _BRANCH_RE.match(value) or ".." in value or value.startswith("-"):
        raise LedgerStateError(f"{field} has an invalid git ref/branch name: {value!r}")
    return value


def _validate_remote_name(value: str) -> str:
    if not isinstance(value, str) or not _REMOTE_RE.match(value) or value.startswith("-"):
        raise LedgerStateError(f"remote has an invalid git remote name: {value!r}")
    return value


def _validate_state_file_name(value: str) -> str:
    if not isinstance(value, str) or not _STATE_FILE_RE.match(value):
        raise LedgerStateError(f"state file path in the state branch must be a single safe filename: {value!r}")
    return value


def _require_sha(value: object, field: str) -> str:
    if not isinstance(value, str) or not _SHA_RE.match(value):
        raise LedgerStateError(f"{field} is not a valid commit SHA: {value!r}")
    return value


def _git_env() -> dict[str, str]:
    env = dict(os.environ)
    env.setdefault("GIT_AUTHOR_NAME", "merge-cost-ledger")
    env.setdefault("GIT_AUTHOR_EMAIL", "merge-cost-ledger@farna.dev")
    env.setdefault("GIT_COMMITTER_NAME", "merge-cost-ledger")
    env.setdefault("GIT_COMMITTER_EMAIL", "merge-cost-ledger@farna.dev")
    return env


def _run_git(
    repo_root: Path,
    args: Sequence[str],
    *,
    input_bytes: bytes | None = None,
    timeout: int = GIT_TIMEOUT_SECONDS,
) -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run(
            ["git", *args],
            cwd=str(repo_root),
            input=input_bytes,
            capture_output=True,
            timeout=timeout,
            check=False,
            env=_git_env(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise LedgerStateError(f"git {' '.join(args)} could not run: {exc}") from exc


def _git_stdout_text(proc: subprocess.CompletedProcess[bytes], context: str) -> str:
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", errors="replace").strip()[:500]
        raise LedgerStateError(f"{context} failed (git exit {proc.returncode}): {detail}")
    try:
        return proc.stdout.decode("utf-8").strip()
    except UnicodeDecodeError as exc:
        raise LedgerStateError(f"{context} produced non-UTF-8 output: {exc}") from exc


def fetch_state_from_git(
    repo_root: str | Path,
    *,
    remote: str = "origin",
    branch: str = STATE_BRANCH_NAME,
    path_in_branch: str = STATE_BRANCH_FILE,
) -> tuple[dict[str, Any], str]:
    root = Path(repo_root).resolve()
    remote = _validate_remote_name(remote)
    branch = _validate_git_ref_name(branch, "branch")
    path_in_branch = _validate_state_file_name(path_in_branch)
    ls = _run_git(root, ["ls-remote", "--heads", remote, f"refs/heads/{branch}"])
    ls_out = _git_stdout_text(ls, f"git ls-remote {remote} refs/heads/{branch}")
    if not ls_out:
        return initial_ledger(), ""
    first_line = ls_out.splitlines()[0]
    parts = first_line.split()
    if len(parts) < 2:
        raise LedgerStateError(f"git ls-remote returned a malformed line for {branch!r}: {first_line!r}")
    ref_sha = _require_sha(parts[0], "state branch ref SHA")
    fetch = _run_git(root, ["fetch", "--no-tags", remote, f"+refs/heads/{branch}:refs/remotes/{remote}/{branch}"])
    _git_stdout_text(fetch, f"git fetch {remote} {branch}")
    show = _run_git(root, ["show", f"refs/remotes/{remote}/{branch}:{path_in_branch}"])
    if show.returncode != 0:
        detail = show.stderr.decode("utf-8", errors="replace").strip()[:300]
        raise LedgerStateError(f"state branch {branch!r} exists but {path_in_branch!r} cannot be read (partial state, fail closed): {detail}")
    raw = show.stdout
    if len(raw) > MAX_STATE_BYTES:
        raise LedgerStateError(f"ledger in state branch exceeds the maximum size {MAX_STATE_BYTES} bytes")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise LedgerInvalidError(f"state branch ledger is not UTF-8: {exc}") from exc
    ledger = parse_ledger_text(text, source=f"{remote}/{branch}:{path_in_branch}")
    return ledger, ref_sha


def write_state_to_git(
    repo_root: str | Path,
    *,
    remote: str,
    branch: str,
    path_in_branch: str,
    ledger: Mapping[str, Any],
    expected_ref: str,
    message: str,
) -> str:
    root = Path(repo_root).resolve()
    remote = _validate_remote_name(remote)
    branch = _validate_git_ref_name(branch, "branch")
    path_in_branch = _validate_state_file_name(path_in_branch)
    expected_ref = _require_sha(expected_ref, "expected_ref") if expected_ref else ""
    if not isinstance(message, str) or not message.strip():
        raise LedgerStateError("state commit message must be non-empty")
    data = serialize_ledger(ledger)
    blob = _git_stdout_text(_run_git(root, ["hash-object", "-w", "--stdin"], input_bytes=data), "git hash-object")
    tree_input = f"100644 blob {blob}\t{path_in_branch}\n".encode()
    tree = _git_stdout_text(_run_git(root, ["mktree"], input_bytes=tree_input), "git mktree")
    commit_args = ["commit-tree", tree]
    if expected_ref:
        commit_args.extend(["-p", expected_ref])
    commit_args.extend(["-m", message])
    new_commit = _git_stdout_text(_run_git(root, commit_args), "git commit-tree")
    _require_sha(new_commit, "new state commit")
    lease = f"--force-with-lease=refs/heads/{branch}:{expected_ref}"
    push = _run_git(root, ["push", lease, remote, f"{new_commit}:refs/heads/{branch}"])
    _git_stdout_text(push, f"git push state branch {branch}")
    return new_commit


def _ref_file_path(state_path: str | Path) -> Path:
    return Path(str(state_path) + ".ref")


def read_state_ref(path: str | Path) -> str | None:
    file_path = Path(path)
    if not file_path.exists():
        return None
    raw = _read_bounded_bytes(file_path, max_bytes=256, label="state ref file")
    try:
        text = raw.decode("utf-8").strip()
    except UnicodeDecodeError as exc:
        raise LedgerStateError(f"state ref file {file_path} is not UTF-8: {exc}") from exc
    if not text:
        return ""
    return _require_sha(text, "state ref file SHA")


def write_state_ref(path: str | Path, ref: str) -> None:
    if ref:
        _require_sha(ref, "state ref SHA")
    _atomic_write_bytes(Path(path), (ref + "\n").encode("utf-8"))


def _ensure_state_local(
    state_path: str | Path,
    ref_path: str | Path,
    *,
    repo_root: str | Path,
    remote: str,
    branch: str,
    path_in_branch: str,
) -> tuple[dict[str, Any], str]:
    state_file = Path(state_path)
    ref_file = Path(ref_path)
    if state_file.exists() and ref_file.exists():
        ledger = load_ledger(state_file)
        ref = read_state_ref(ref_file)
        if ref is None:
            raise LedgerStateError(f"state ref file {ref_file} is missing while state exists")
        return ledger, ref
    ledger, ref = fetch_state_from_git(repo_root, remote=remote, branch=branch, path_in_branch=path_in_branch)
    save_ledger(state_file, ledger)
    write_state_ref(ref_file, ref)
    return ledger, ref


def apply_state_transition(
    state_path: str | Path,
    ref_path: str | Path,
    *,
    repo_root: str | Path,
    remote: str,
    branch: str,
    path_in_branch: str,
    operation: Callable[[dict[str, Any]], dict[str, Any]],
    message: str,
) -> tuple[dict[str, Any], dict[str, Any], str]:
    root = Path(repo_root).resolve()
    ledger, ref = _ensure_state_local(
        state_path,
        ref_path,
        repo_root=root,
        remote=remote,
        branch=branch,
        path_in_branch=path_in_branch,
    )
    with FileLock(_lock_path_for(state_path)):
        ledger = load_ledger(state_path)
        result = operation(ledger)
        new_ref = ref
        if result.get("changed"):
            save_ledger(state_path, ledger)
            new_ref = write_state_to_git(
                root,
                remote=remote,
                branch=branch,
                path_in_branch=path_in_branch,
                ledger=ledger,
                expected_ref=ref,
                message=message,
            )
            write_state_ref(ref_path, new_ref)
    return ledger, result, new_ref


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _write_github_output(path: str, pairs: Sequence[tuple[str, str]]) -> None:
    if not path:
        return
    with Path(path).open("a", encoding="utf-8") as handle:
        handle.writelines(f"{key}={value}\n" for key, value in pairs)


def _parse_now(raw: str | None) -> datetime:
    if not raw:
        return datetime.now(UTC)
    parsed = datetime.fromisoformat(raw)
    if parsed.tzinfo is None:
        raise LedgerInvalidError("--now must carry a timezone offset")
    return parsed.astimezone(UTC)


def _run_transition(
    args: argparse.Namespace,
    operation: Callable[[dict[str, Any]], dict[str, Any]],
    *,
    message: str,
) -> tuple[dict[str, Any], dict[str, Any], str]:
    return apply_state_transition(
        args.state,
        args.ref_file,
        repo_root=Path(args.repo_root),
        remote=args.remote,
        branch=args.branch,
        path_in_branch=args.path_in_branch,
        operation=operation,
        message=message,
    )


def _cmd_fetch(args: argparse.Namespace) -> int:
    ledger, ref = fetch_state_from_git(args.repo_root, remote=args.remote, branch=args.branch, path_in_branch=args.path_in_branch)
    save_ledger(args.state, ledger)
    write_state_ref(args.ref_file, ref)
    _write_github_output(
        args.github_output,
        [
            ("state_ref", ref),
            ("revision", str(ledger["revision"])),
            ("reservations", str(len(ledger["reservations"]))),
            ("unmatched", str(len(ledger["unmatched"]))),
        ],
    )
    print(f"merge_cost_ledger: fetched ref={ref or 'none'} revision={ledger['revision']} reservations={len(ledger['reservations'])}")
    return 0


def _cmd_reserve(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    worst_case = config["worst_case"].get(args.kind, None)
    if worst_case is None:
        raise LedgerInvalidError(f"unknown reservation kind {args.kind!r}")
    current = _parse_now(args.now)

    def operation(ledger: dict[str, Any]) -> dict[str, Any]:
        return reserve_cost(
            ledger,
            args.reservation_id,
            args.kind,
            worst_case,
            now=current,
            config=config,
            dispatch_ref=args.dispatch_ref,
        )

    _ledger, result, new_ref = _run_transition(
        args,
        operation,
        message=f"merge_cost_ledger: reserve {args.kind} {args.reservation_id}",
    )
    verdict = str(result["verdict"])
    if verdict == VERDICT_WARN:
        print("::warning::merge_cost_ledger: " + "; ".join(result["reasons"]))
    _write_github_output(
        args.github_output,
        [
            ("reserved", "true" if result["status"] in (STATUS_RESERVED, STATUS_ORPHAN, STATUS_SETTLED) else "false"),
            ("reservation_id", result["reservation_id"]),
            ("status", str(result["status"])),
            ("verdict", verdict),
            ("changed", "true" if result["changed"] else "false"),
            ("state_ref", new_ref),
        ],
    )
    print(f"merge_cost_ledger: reserved {result['reservation_id']} kind={args.kind} status={result['status']} verdict={verdict} changed={bool(result['changed'])} ref={new_ref or 'none'}")
    return 0


def _cmd_settle(args: argparse.Namespace) -> int:
    raw = _read_bounded_bytes(Path(args.observation), max_bytes=MAX_CONFIG_BYTES, label="observation file")
    try:
        observation = json.loads(raw.decode("utf-8"), object_pairs_hook=_reject_duplicate_keys, parse_constant=_reject_constant)
    except LedgerInvalidError:
        raise
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise LedgerInvalidError(f"observation file is not valid UTF-8 JSON: {exc}") from exc
    _ledger, result, new_ref = _run_transition(
        args,
        lambda current: settle_reservation(current, args.reservation_id, observation),
        message=f"merge_cost_ledger: settle {args.reservation_id}",
    )
    _write_github_output(
        args.github_output,
        [
            ("reservation_id", args.reservation_id),
            ("status", str(result["status"])),
            ("changed", "true" if result["changed"] else "false"),
            ("state_ref", new_ref),
        ],
    )
    print(f"merge_cost_ledger: settled {args.reservation_id} status={result['status']} changed={bool(result['changed'])} ref={new_ref or 'none'}")
    return 0


def _cmd_reconcile(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    records = parse_records_file(args.records)
    current = _parse_now(args.now)
    ledger, result, new_ref = _run_transition(
        args,
        lambda state: reconcile_ledger(state, records=records, now=current, config=config),
        message=f"merge_cost_ledger: reconcile {len(records)} record(s)",
    )
    _write_github_output(
        args.github_output,
        [
            ("settled", str(len(result["settled"]))),
            ("orphaned", str(len(result["orphaned"]))),
            ("released", str(len(result["released"]))),
            ("unmatched", str(len(result["unmatched"]))),
            ("blocked", "true" if result["blocked"] else "false"),
            ("changed", "true" if result["changed"] else "false"),
            ("state_ref", new_ref),
        ],
    )
    if result["blocked"]:
        print("::error::merge_cost_ledger: accounting state is unknown (unmatched observed record(s): " + ", ".join(result["unmatched"]) + "); failing closed.")
        return 1
    print(f"merge_cost_ledger: reconciled settled={result['settled']} orphaned={result['orphaned']} released={result['released']} unmatched={result['unmatched']} revision={ledger['revision']}")
    return 0


def _cmd_resolve_unmatched(args: argparse.Namespace) -> int:
    current = _parse_now(args.now)
    ledger, result, new_ref = _run_transition(
        args,
        lambda state: resolve_unmatched(
            state,
            args.record_id,
            confirmed=args.confirmed,
            reason=args.reason,
            now=current,
        ),
        message=f"merge_cost_ledger: resolve unmatched {args.record_id}",
    )
    _write_github_output(
        args.github_output,
        [("record_id", args.record_id), ("reservation_id", result["reservation_id"]), ("state_ref", new_ref)],
    )
    print(f"merge_cost_ledger: resolved unmatched {args.record_id} as {result['reservation_id']} revision={ledger['revision']}")
    return 0


def _cmd_build_records(args: argparse.Namespace) -> int:
    raw = _read_bounded_bytes(Path(args.jobs_file), max_bytes=MAX_RECORDS_BYTES, label="jobs payload")
    try:
        payload = json.loads(raw.decode("utf-8"), object_pairs_hook=_reject_duplicate_keys, parse_constant=_reject_constant)
    except LedgerInvalidError:
        raise
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise LedgerInvalidError(f"jobs payload is not valid UTF-8 JSON: {exc}") from exc
    observed_at = _parse_now(args.observed_at)
    records = build_run_observations(
        payload,
        run_id=args.run_id,
        run_attempt=args.run_attempt,
        validation_reserved=args.validation_reserved,
        validation_reservation_id=args.validation_reservation_id,
        validation_result=args.validation_result,
        repair_reserved=args.repair_reserved,
        repair_reservation_id=args.repair_reservation_id,
        repair_delivered=args.repair_delivered,
        diagnostic_reserved=args.diagnostic_reserved,
        diagnostic_reservation_id=args.diagnostic_reservation_id,
        diagnostic_delivered=args.diagnostic_delivered,
        observed_at=observed_at,
    )
    output = Path(args.out)
    _atomic_write_bytes(
        output,
        (json.dumps({"records": records}, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8"),
    )
    print(f"merge_cost_ledger: built {len(records)} observation record(s)")
    return 0


def _add_state_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--state", required=True, help="local durable ledger file path")
    parser.add_argument("--ref-file", required=True, help="sidecar file holding the observed state-branch ref SHA")
    parser.add_argument("--repo-root", default=".")
    parser.add_argument("--remote", default="origin")
    parser.add_argument("--branch", default=STATE_BRANCH_NAME)
    parser.add_argument("--path-in-branch", default=STATE_BRANCH_FILE)
    parser.add_argument("--github-output", default="")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Rolling internal merge-queue cost ledger (FAR-3478)")
    sub = parser.add_subparsers(dest="command", required=True)

    fetch_parser = sub.add_parser("fetch", help="Fetch the durable ledger state branch")
    _add_state_args(fetch_parser)
    fetch_parser.set_defaults(func=_cmd_fetch)

    reserve_parser = sub.add_parser("reserve", help="Atomically reserve worst-case spend before dispatch")
    _add_state_args(reserve_parser)
    reserve_parser.add_argument("--config", required=True)
    reserve_parser.add_argument("--reservation-id", required=True)
    reserve_parser.add_argument("--kind", required=True, choices=sorted(DISPATCH_KINDS))
    reserve_parser.add_argument("--dispatch-ref", default=None)
    reserve_parser.add_argument("--now", default=None)
    reserve_parser.set_defaults(func=_cmd_reserve)

    settle_parser = sub.add_parser("settle", help="Settle one reservation from an observation file")
    _add_state_args(settle_parser)
    settle_parser.add_argument("--reservation-id", required=True)
    settle_parser.add_argument("--observation", required=True)
    settle_parser.set_defaults(func=_cmd_settle)

    reconcile_parser = sub.add_parser("reconcile", help="Reconcile reservations against observation records")
    _add_state_args(reconcile_parser)
    reconcile_parser.add_argument("--config", required=True)
    reconcile_parser.add_argument("--records", default="")
    reconcile_parser.add_argument("--now", default=None)
    reconcile_parser.set_defaults(func=_cmd_reconcile)

    resolve_parser = sub.add_parser("resolve-unmatched", help="Absorb an unmatched observed record after confirmation")
    _add_state_args(resolve_parser)
    resolve_parser.add_argument("--record-id", required=True)
    resolve_parser.add_argument("--reason", required=True)
    resolve_parser.add_argument("--confirmed", action="store_true")
    resolve_parser.add_argument("--now", default=None)
    resolve_parser.set_defaults(func=_cmd_resolve_unmatched)

    build_parser_ = sub.add_parser("build-records", help="Build observation records for one GitHub run")
    build_parser_.add_argument("--jobs-file", required=True)
    build_parser_.add_argument("--out", required=True)
    build_parser_.add_argument("--run-id", required=True)
    build_parser_.add_argument("--run-attempt", required=True)
    build_parser_.add_argument("--validation-reserved", default="false")
    build_parser_.add_argument("--validation-reservation-id", default="")
    build_parser_.add_argument("--validation-result", default="")
    build_parser_.add_argument("--repair-reserved", default="false")
    build_parser_.add_argument("--repair-reservation-id", default="")
    build_parser_.add_argument("--repair-delivered", default="false")
    build_parser_.add_argument("--diagnostic-reserved", default="false")
    build_parser_.add_argument("--diagnostic-reservation-id", default="")
    build_parser_.add_argument("--diagnostic-delivered", default="false")
    build_parser_.add_argument("--observed-at", default=None)
    build_parser_.set_defaults(func=_cmd_build_records)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except LedgerError as exc:
        print(f"::error::merge_cost_ledger: {exc}", file=sys.stderr)
        return 1
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"::error::merge_cost_ledger: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
