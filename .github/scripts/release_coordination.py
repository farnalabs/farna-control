#!/usr/bin/env python3
"""Durable release/merge coordination for FAR-3477.

One short exclusive durable coordination lock serialises protected release
marker mutations (``release-freeze`` / ``release-publication-hold``), the
pinned promote publication transaction, the merge queue's landing critical
section, explicit cancellation and watchdog/startup reconciliation.

The lock and transaction record are persisted in a dedicated git state branch
(``release-coordination-state``) using a compare-and-swap lease push.  An
operation whose outcome cannot be proven is marked ``ambiguous`` and KEEPS the
lock; reconciliation must restore the freeze/alerts before the lock can be
cleared, and never authorises, resumes, publishes or thaws.  Tests and local
rehearsals may point ``RELEASE_COORDINATION_STATE_FILE`` at a local JSON file
(still protected by an exclusive sidecar file lock).

The marker mutation path is an authorised service operation: it requires
``RELEASE_COORDINATION_AUTHORIZED=1`` and a held coordination lock.
"""

from __future__ import annotations

import argparse
import contextlib
import copy
import importlib
import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterator, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Self

SCHEMA_VERSION = 1
STATE_BRANCH = "release-coordination-state"
STATE_PATH = "release-coordination.json"
_REF_PREFIX = "refs/heads/"

FREEZE_REF = "release-freeze"
HOLD_REF = "release-publication-hold"
MARKER_REFS = frozenset({FREEZE_REF, HOLD_REF})

ACTIVE = "active"
AMBIGUOUS = "ambiguous"
RELEASED = "released"
UNKNOWN = "unknown"
PENDING = "pending"
LANDED = "landed"
RESTORED = "restored"
CANCELLED = "cancelled"
BLOCKED = "blocked"

OPERATION_PROMOTE = "promote"
OPERATION_MERGE = "merge"
OPERATION_WATCHDOG = "watchdog"
OPERATION_STARTUP = "startup"
OPERATION_CANCEL = "cancel"
OPERATION_MARKER = "marker"
ALLOWED_OPERATIONS = frozenset({OPERATION_PROMOTE, OPERATION_MERGE, OPERATION_WATCHDOG, OPERATION_STARTUP, OPERATION_CANCEL, OPERATION_MARKER})

MAX_LOCK_SECONDS_DEFAULT = 600
MAX_STATE_BYTES = 512 * 1024
SHA_RE = re.compile(r"^[0-9a-f]{40}([0-9a-f]{24})?$")
REF_RE = re.compile(r"^[a-z][a-z0-9-]{0,63}$")
REMOTE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$")


class CoordinationError(RuntimeError):
    """A release coordination invariant could not be proven (fail closed)."""


class LockContentionError(CoordinationError):
    """Another waiter won the durable compare-and-swap lock."""


class AmbiguousOperationError(CoordinationError):
    """The outcome of a durable operation is unknown; the lock stays held."""


def _now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _parse_iso(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    normalised = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(normalised)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def _require_sha(value: object, field: str) -> str:
    if not isinstance(value, str) or not SHA_RE.match(value):
        raise CoordinationError(f"{field} must be a lowercase hex commit SHA")
    return value


def _require_ref(value: object) -> str:
    if not isinstance(value, str) or not REF_RE.match(value):
        raise CoordinationError(f"unsupported release marker ref {value!r}")
    if value not in MARKER_REFS:
        raise CoordinationError(f"refusing to mutate non-release marker ref {value!r}")
    return value


def _require_pr(value: object, field: str = "pull request number") -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 1 or value > 2_147_483_647:
        raise CoordinationError(f"{field} must be a positive integer")
    return value


def initial_state() -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "revision": 0,
        "lock": None,
        "transaction": None,
        "publication_intent": None,
        "promote_pr": None,
        "freeze": {"status": UNKNOWN, "sha": None},
        "last_recovery": None,
        "events": [],
    }


def _validate_lock_record(lock: object) -> None:
    if not isinstance(lock, dict):
        raise CoordinationError("invalid coordination lock record")
    if lock.get("status") not in {ACTIVE, AMBIGUOUS}:
        raise CoordinationError(f"unknown coordination lock status {lock.get('status')!r}; blocking")
    if not isinstance(lock.get("owner"), str) or not lock["owner"]:
        raise CoordinationError("coordination lock has no owner")
    if not isinstance(lock.get("token"), str) or not lock["token"]:
        raise CoordinationError("coordination lock has no token")
    if lock.get("operation") not in ALLOWED_OPERATIONS:
        raise CoordinationError(f"coordination lock has unknown operation {lock.get('operation')!r}; blocking")
    if _parse_iso(lock.get("acquired_at")) is None:
        raise CoordinationError("coordination lock has an invalid acquisition timestamp")


def _validate_transaction_record(transaction: object) -> None:
    if not isinstance(transaction, dict):
        raise CoordinationError("invalid coordination transaction record")
    if transaction.get("status") not in {ACTIVE, AMBIGUOUS, RELEASED}:
        raise CoordinationError(f"unknown coordination transaction status {transaction.get('status')!r}; blocking")


def _validate_publication_intent(intent: object) -> None:
    if not isinstance(intent, dict):
        raise CoordinationError("invalid publication intent")
    if intent.get("status") not in {PENDING, LANDED, RESTORED, CANCELLED, BLOCKED}:
        raise CoordinationError(f"unknown publication intent status {intent.get('status')!r}; blocking")
    _require_sha(intent.get("target_sha"), "publication_intent.target_sha")
    if not isinstance(intent.get("version"), str) or not intent["version"].strip():
        raise CoordinationError("publication intent has no version")


def _validate_promote_pr_record(promote_pr: object) -> None:
    if not isinstance(promote_pr, dict):
        raise CoordinationError("invalid promote PR record")
    _require_pr(promote_pr.get("number"))
    _require_sha(promote_pr.get("head_sha"), "promote_pr.head_sha")
    if promote_pr.get("status") not in {PENDING, LANDED, RESTORED, CANCELLED, BLOCKED}:
        raise CoordinationError(f"unknown promote PR status {promote_pr.get('status')!r}; blocking")


def _validate_freeze_record(freeze: object) -> None:
    if not isinstance(freeze, dict) or freeze.get("status") not in {"present", "absent", UNKNOWN}:
        raise CoordinationError("invalid freeze observation state")


def _validate_state(value: object) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise CoordinationError("coordination state is not an object")
    state = copy.deepcopy(dict(value))
    if state.get("schema_version") != SCHEMA_VERSION:
        raise CoordinationError("unknown coordination-state schema; refusing to mutate")
    if not isinstance(state.get("revision"), int) or isinstance(state.get("revision"), bool) or state["revision"] < 0:
        raise CoordinationError("invalid coordination-state revision")
    lock = state.get("lock")
    if lock is not None:
        _validate_lock_record(lock)
    transaction = state.get("transaction")
    if transaction is not None:
        _validate_transaction_record(transaction)
    intent = state.get("publication_intent")
    if intent is not None:
        _validate_publication_intent(intent)
    promote_pr = state.get("promote_pr")
    if promote_pr is not None:
        _validate_promote_pr_record(promote_pr)
    _validate_freeze_record(state.get("freeze"))
    return state


def _append_event(state: dict[str, Any], kind: str, **fields: Any) -> None:
    events = state.setdefault("events", [])
    if isinstance(events, list):
        events.append({"at": _now(), "kind": kind, **fields})
        del events[:-32]


def _lock_token(owner: str, operation: str, revision: int) -> str:
    return f"{operation}:{revision + 1}:{owner}"


def acquire_in_state(state: Mapping[str, Any], *, owner: str, operation: str, now: str | None = None) -> dict[str, Any]:
    """Pure transition: take the short exclusive lock or fail closed."""
    value = _validate_state(state)
    if not isinstance(owner, str) or not owner.strip():
        raise CoordinationError("coordination lock owner is required")
    if operation not in ALLOWED_OPERATIONS:
        raise CoordinationError(f"unsupported coordination operation {operation!r}")
    if value.get("lock") is not None:
        lock = value["lock"]
        raise CoordinationError(f"coordination lock held by {lock['owner']} for {lock['operation']} (status={lock['status']}); refusing concurrent mutation")
    transaction = value.get("transaction")
    if transaction is not None and transaction.get("status") in {AMBIGUOUS, ACTIVE}:
        raise CoordinationError("unresolved coordination transaction; reconcile before mutating")
    stamp = now or _now()
    token = _lock_token(owner, operation, int(value["revision"]))
    value["lock"] = {
        "status": ACTIVE,
        "owner": owner,
        "operation": operation,
        "token": token,
        "acquired_at": stamp,
    }
    value["transaction"] = {"status": ACTIVE, "owner": owner, "operation": operation, "token": token, "started_at": stamp}
    value["revision"] = int(value["revision"]) + 1
    _append_event(value, "lock_acquired", owner=owner, operation=operation, token=token)
    return value


def _require_active_lock(state: Mapping[str, Any], token: str) -> dict[str, Any]:
    lock = state.get("lock")
    if not isinstance(lock, dict) or lock.get("status") != ACTIVE:
        raise CoordinationError("no active coordination lock")
    if lock.get("token") != token:
        raise CoordinationError("coordination lock token does not match the active owner")
    return lock


def begin_publication_in_state(
    state: Mapping[str, Any],
    *,
    token: str,
    version: str,
    target_sha: str,
    promote_pr: int,
    promote_head: str,
) -> dict[str, Any]:
    """Record the durable intent and exclusive promote PR before thawing."""
    value = _validate_state(state)
    lock = _require_active_lock(value, token)
    if lock["operation"] != OPERATION_PROMOTE:
        raise CoordinationError("publication intent requires the promote coordination lock")
    if value.get("publication_intent") is not None or value.get("promote_pr") is not None:
        raise CoordinationError("a publication intent already exists; refusing a second promotion")
    if not isinstance(version, str) or not version.strip():
        raise CoordinationError("publication intent requires a version")
    target_sha = _require_sha(target_sha, "target_sha")
    promote_pr = _require_pr(promote_pr)
    promote_head = _require_sha(promote_head, "promote_head")
    value["publication_intent"] = {
        "version": version,
        "target_sha": target_sha,
        "status": PENDING,
        "created_at": _now(),
    }
    value["promote_pr"] = {"number": promote_pr, "head_sha": promote_head, "status": PENDING}
    value["revision"] = int(value["revision"]) + 1
    _append_event(value, "publication_intent_recorded", version=version, target_sha=target_sha, promote_pr=promote_pr)
    return value


def release_in_state(state: Mapping[str, Any], *, token: str, outcome: str) -> dict[str, Any]:
    """Release a lock only with an explicit non-ambiguous outcome."""
    value = _validate_state(state)
    _require_active_lock(value, token)
    if outcome not in {"success", "failure-restored", "failure", "cancelled"}:
        raise CoordinationError("lock release requires an explicit known outcome")
    transaction = value.get("transaction") or {}
    value["transaction"] = {**transaction, "status": RELEASED, "outcome": outcome, "ended_at": _now()}
    value["lock"] = None
    value["revision"] = int(value["revision"]) + 1
    _append_event(value, "lock_released", outcome=outcome, token=token)
    return value


def mark_ambiguous_in_state(state: Mapping[str, Any], *, token: str, reason: str) -> dict[str, Any]:
    """Persist an ambiguous outcome and NEVER release the lock."""
    value = _validate_state(state)
    lock = _require_active_lock(value, token)
    if not reason.strip():
        raise CoordinationError("ambiguous outcome requires a reason")
    lock["status"] = AMBIGUOUS
    lock["ambiguous_reason"] = reason
    lock["ambiguous_at"] = _now()
    transaction = value.get("transaction") or {}
    value["transaction"] = {
        **transaction,
        "status": AMBIGUOUS,
        "reason": reason,
        "updated_at": _now(),
    }
    value["revision"] = int(value["revision"]) + 1
    _append_event(value, "operation_ambiguous", reason=reason, token=token)
    return value


def cancel_in_state(
    state: Mapping[str, Any],
    *,
    token: str,
    reason: str,
    restore_sha: str | None = None,
) -> dict[str, Any]:
    """Explicit durable cancellation transaction (caller restores freeze first)."""
    value = _validate_state(state)
    lock = _require_active_lock(value, token)
    if lock["operation"] != OPERATION_CANCEL:
        raise CoordinationError("cancellation requires the explicit cancel lock")
    if not isinstance(reason, str) or not reason.strip():
        raise CoordinationError("cancellation requires a reason")
    intent = value.get("publication_intent")
    if isinstance(intent, dict):
        intent["status"] = CANCELLED
        intent["cancelled_at"] = _now()
        intent["cancel_reason"] = reason
        if restore_sha is not None:
            intent["restored_sha"] = _require_sha(restore_sha, "restore_sha")
        value["freeze"] = {"status": "present", "sha": intent.get("restored_sha") or intent["target_sha"]}
    promote_pr = value.get("promote_pr")
    if isinstance(promote_pr, dict):
        promote_pr["status"] = CANCELLED
    value["transaction"] = {
        "status": RELEASED,
        "owner": lock["owner"],
        "operation": OPERATION_CANCEL,
        "token": token,
        "reason": reason,
        "outcome": "cancelled",
        "ended_at": _now(),
    }
    value["lock"] = None
    value["revision"] = int(value["revision"]) + 1
    _append_event(value, "promotion_cancelled", reason=reason, restored_sha=restore_sha)
    return value


def authorize_standalone_landing(state: Mapping[str, Any], *, pr_number: int, head_sha: str) -> None:
    """Only the pinned promote PR/head may use the standalone landing path."""
    value = _validate_state(state)
    pr_number = _require_pr(pr_number)
    head_sha = _require_sha(head_sha, "head_sha")
    intent = value.get("publication_intent")
    promote_pr = value.get("promote_pr")
    if not isinstance(intent, dict) or intent.get("status") != PENDING:
        raise CoordinationError("no active release publication intent authorises standalone landing")
    if not isinstance(promote_pr, dict) or promote_pr.get("status") != PENDING:
        raise CoordinationError("no active pinned promote PR authorises standalone landing")
    if promote_pr.get("number") != pr_number:
        raise CoordinationError(f"PR #{pr_number} is not the pinned promote PR #{promote_pr.get('number')}; refusing standalone landing")
    if promote_pr.get("head_sha") != head_sha:
        raise CoordinationError(f"PR #{pr_number} head {head_sha} is not the pinned promote head {promote_pr.get('head_sha')}; refusing standalone landing")


def validate_merge_batch(
    state: Mapping[str, Any],
    *,
    pr_numbers: Sequence[int],
    source_heads: Mapping[int, str] | None = None,
) -> dict[str, Any]:
    """Validate a merge batch against any active pinned promotion.

    A batch that includes the pinned promote PR may only be the standalone
    batch for that exact PR/head; ordinary batches remain allowed.
    """
    value = _validate_state(state)
    numbers = [_require_pr(number) for number in pr_numbers]
    if not numbers:
        raise CoordinationError("merge batch has no PR numbers")
    promote_pr = value.get("promote_pr")
    intent = value.get("publication_intent")
    if isinstance(promote_pr, dict) and promote_pr.get("status") == PENDING and isinstance(intent, dict):
        pinned = int(promote_pr["number"])
        if pinned in numbers:
            if numbers != [pinned]:
                raise CoordinationError(f"pinned promote PR #{pinned} cannot be mixed into a multi-PR batch ({numbers}); refusing")
            if source_heads is not None:
                head = source_heads.get(pinned)
                if head is not None:
                    authorize_standalone_landing(value, pr_number=pinned, head_sha=head)
            return {"standalone_promote_pr": pinned}
    return {"standalone_promote_pr": None}


def mark_publication_landed_in_state(
    state: Mapping[str, Any],
    *,
    token: str,
    pr_numbers: Sequence[int],
    landing_commit: str | None,
) -> dict[str, Any]:
    """Record a successful landing of the pinned promote PR under the lock."""
    value = _validate_state(state)
    _require_active_lock(value, token)
    numbers = [_require_pr(number) for number in pr_numbers]
    promote_pr = value.get("promote_pr")
    intent = value.get("publication_intent")
    if isinstance(promote_pr, dict) and promote_pr.get("status") == PENDING and isinstance(intent, dict) and int(promote_pr["number"]) in numbers:
        if numbers != [int(promote_pr["number"])]:
            raise CoordinationError("pinned promote PR landed in a mixed batch; refusing")
        promote_pr["status"] = LANDED
        intent["status"] = LANDED
        if landing_commit is not None:
            intent["landing_commit"] = _require_sha(landing_commit, "landing_commit")
    value["revision"] = int(value["revision"]) + 1
    _append_event(value, "publication_landing_recorded", pr_numbers=numbers, landing_commit=landing_commit)
    return value


def _record_reconcile_blocked(
    value: dict[str, Any],
    *,
    stamp: str,
    observed_freeze: str,
    reason: str,
    record_recovery: bool,
) -> tuple[dict[str, Any], str]:
    _append_event(value, "reconcile_blocked", reason=reason)
    if record_recovery:
        value["last_recovery"] = {"at": stamp, "action": BLOCKED, "reason": reason, "freeze": observed_freeze}
        value["revision"] = int(value["revision"]) + 1
    return value, BLOCKED


def _reconcile_active_lock(
    value: dict[str, Any],
    lock: Mapping[str, Any],
    now_dt: datetime,
    *,
    max_lock_seconds: int,
    stamp: str,
    observed_freeze: str,
    pending_promotion: bool,
) -> tuple[dict[str, Any], str] | None:
    acquired = _parse_iso(lock.get("acquired_at"))
    if acquired is None:
        raise CoordinationError("coordination lock acquisition time is unknown; blocking")
    age = (now_dt - acquired).total_seconds()
    if lock.get("status") == ACTIVE:
        if age <= max_lock_seconds:
            return value, "busy"
        if pending_promotion:
            # A runner killed between recording the promote intent and releasing
            # the lock leaves an ACTIVE lock (not AMBIGUOUS) plus a PENDING
            # intent. Let the publication-intent handler restore the freeze and
            # block the intent instead of stranding the thawed state.
            return None
        # Interrupted/stale operation without a promotion intent: block, alert,
        # and never mutate.
        _append_event(value, "reconcile_blocked", reason="stale-or-interrupted-lock", age_seconds=int(age))
        value["last_recovery"] = {"at": stamp, "action": BLOCKED, "reason": "stale-or-interrupted-lock", "freeze": observed_freeze}
        value["revision"] = int(value["revision"]) + 1
        return value, BLOCKED
    if lock.get("status") != AMBIGUOUS:
        return _record_reconcile_blocked(
            value,
            stamp=stamp,
            observed_freeze=observed_freeze,
            reason="unknown-lock-status",
            record_recovery=False,
        )
    if observed_freeze == UNKNOWN:
        return _record_reconcile_blocked(
            value,
            stamp=stamp,
            observed_freeze=observed_freeze,
            reason="unknown-freeze-state",
            record_recovery=True,
        )
    return None


def _block_publication_intent(
    value: dict[str, Any],
    intent: dict[str, Any],
    *,
    stamp: str,
    reason: str,
) -> None:
    intent["status"] = BLOCKED
    intent["blocked_at"] = stamp
    intent["blocked_reason"] = reason
    promote_pr = value.get("promote_pr")
    if isinstance(promote_pr, dict):
        promote_pr["status"] = BLOCKED


def _pending_promotion_action(
    value: dict[str, Any],
    intent: object,
    *,
    observed_freeze: str,
    stamp: str,
) -> str | None:
    if not isinstance(intent, dict):
        return None
    if observed_freeze == "absent":
        # Restore the authoritative freeze; block the intent so nothing resumes.
        target = _require_sha(intent.get("target_sha"), "publication_intent.target_sha")
        value["freeze"] = {"status": "present", "sha": target}
        _block_publication_intent(
            value,
            intent,
            stamp=stamp,
            reason="reconcile restored freeze after interrupted/stale promotion",
        )
        _append_event(value, "reconcile_restored_freeze", target_sha=target)
        return "restore-freeze-and-alert"
    if observed_freeze == "present":
        # A still-frozen promotion intent is safe; alert only, never resume.
        _block_publication_intent(
            value,
            intent,
            stamp=stamp,
            reason="reconcile found freeze still present; promotion requires explicit re-dispatch",
        )
        _append_event(value, "reconcile_alerted_freeze_present")
        return "alert"
    return None


def _ambiguous_lock_action(
    value: dict[str, Any],
    *,
    observed_freeze: str,
    stamp: str,
) -> str | tuple[dict[str, Any], str]:
    if observed_freeze == "absent":
        return _record_reconcile_blocked(
            value,
            stamp=stamp,
            observed_freeze=observed_freeze,
            reason="ambiguous-lock-without-authoritative-freeze",
            record_recovery=True,
        )
    _append_event(value, "reconcile_alerted_ambiguous_lock_recovered")
    return "alert"


def _determine_reconcile_action(
    value: dict[str, Any],
    *,
    intent: object,
    pending_promotion: bool,
    lock: object,
    observed_freeze: str,
    stamp: str,
) -> str | tuple[dict[str, Any], str]:
    if pending_promotion:
        action = _pending_promotion_action(value, intent, observed_freeze=observed_freeze, stamp=stamp)
        if action is not None:
            return action
    if isinstance(lock, dict) and lock.get("status") == AMBIGUOUS:
        return _ambiguous_lock_action(value, observed_freeze=observed_freeze, stamp=stamp)
    if observed_freeze == UNKNOWN:
        return _record_reconcile_blocked(
            value,
            stamp=stamp,
            observed_freeze=observed_freeze,
            reason="unknown-freeze-state",
            record_recovery=True,
        )
    return "no-op"


def reconcile_in_state(
    state: Mapping[str, Any],
    *,
    observed_freeze: str,
    mode: str,
    now: str | None = None,
    max_lock_seconds: int = MAX_LOCK_SECONDS_DEFAULT,
) -> tuple[dict[str, Any], str]:
    """Watchdog/startup reconciliation: restore freeze and alert only.

    This function NEVER authorises, resumes, publishes or thaws.  An active
    fresh lock is busy; an interrupted/stale/ambiguous lock blocks; an unknown
    freeze state blocks.  When a broken promotion intent is proven to have
    thawed the freeze, the freeze is restored and the intent is marked blocked
    so no caller can resume publication automatically.
    """
    value = _validate_state(state)
    if mode not in {OPERATION_WATCHDOG, OPERATION_STARTUP}:
        raise CoordinationError("reconcile mode must be watchdog or startup")
    if observed_freeze not in {"present", "absent", UNKNOWN}:
        raise CoordinationError("unknown freeze observation")
    stamp = now or _now()
    now_dt = _parse_iso(stamp)
    if now_dt is None:
        raise CoordinationError("invalid reconciliation timestamp")
    lock = value.get("lock")
    intent = value.get("publication_intent")
    pending_promotion = isinstance(intent, dict) and intent.get("status") == PENDING
    if isinstance(lock, dict):
        active_outcome = _reconcile_active_lock(
            value,
            lock,
            now_dt,
            max_lock_seconds=max_lock_seconds,
            stamp=stamp,
            observed_freeze=observed_freeze,
            pending_promotion=pending_promotion,
        )
        if active_outcome is not None:
            return active_outcome
    action_outcome = _determine_reconcile_action(
        value,
        intent=intent,
        pending_promotion=pending_promotion,
        lock=lock,
        observed_freeze=observed_freeze,
        stamp=stamp,
    )
    if isinstance(action_outcome, tuple):
        return action_outcome
    action = action_outcome
    if isinstance(lock, dict):
        transaction = value.get("transaction") or {}
        value["transaction"] = {
            **transaction,
            "status": RELEASED,
            "outcome": action,
            "reconciled_at": stamp,
        }
        value["lock"] = None
    value["last_recovery"] = {"at": stamp, "action": action, "freeze": observed_freeze}
    value["revision"] = int(value["revision"]) + 1
    return value, action


# ---------------------------------------------------------------------------
# Durable stores
# ---------------------------------------------------------------------------


class _FileLock:
    """Exclusive process lock for the local-state test/rehearsal backend."""

    def __init__(self, path: Path) -> None:
        self.path = path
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
        except BaseException:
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


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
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


class LocalFileStore:
    """Local JSON state file with an exclusive sidecar lock (tests/rehearsals)."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.lock_path = Path(str(path) + ".lock")

    @contextlib.contextmanager
    def locked(self) -> Iterator[None]:
        with _FileLock(self.lock_path):
            yield

    def read(self) -> tuple[dict[str, Any], str]:
        if not self.path.exists():
            return initial_state(), ""
        raw = self.path.read_bytes()
        if len(raw) > MAX_STATE_BYTES:
            raise CoordinationError("coordination state exceeds maximum size")
        try:
            data = json.loads(raw.decode("utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise CoordinationError(f"coordination state unreadable: {exc}") from exc
        return _validate_state(data), "local"

    def write(self, state: Mapping[str, Any], expected_ref: str) -> str:
        value = _validate_state(state)
        if expected_ref not in {"", "local"}:
            raise LockContentionError("local coordination state ref mismatch")
        raw = (json.dumps(value, sort_keys=True, indent=2) + "\n").encode("utf-8")
        _atomic_write(self.path, raw)
        return "local"


class GitStateStore:
    """CAS-protected JSON state on a dedicated remote git branch."""

    def __init__(self, repo_root: str | Path, *, remote: str = "origin", branch: str = STATE_BRANCH, path_in_branch: str = STATE_PATH) -> None:
        if not REMOTE_RE.match(str(remote)) or str(remote).startswith("-"):
            raise CoordinationError(f"invalid git remote {remote!r}")
        if not BRANCH_RE.match(str(branch)) or ".." in str(branch):
            raise CoordinationError(f"invalid coordination state branch {branch!r}")
        if not isinstance(path_in_branch, str) or not path_in_branch or path_in_branch.startswith("/") or ".." in path_in_branch:
            raise CoordinationError(f"invalid coordination state path {path_in_branch!r}")
        self.repo_root = Path(repo_root).resolve()
        self.remote = remote
        self.branch = branch
        self.path_in_branch = path_in_branch

    @contextlib.contextmanager
    def locked(self) -> Iterator[None]:
        # Cross-runner exclusion is the git lease; local lock is not required.
        yield

    def _git(self, *args: str, input_bytes: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
        try:
            return subprocess.run(
                [
                    "git",
                    "-c",
                    "user.name=release-coordination-bot",
                    "-c",
                    "user.email=release-coordination-bot@farna.dev",
                    *args,
                ],
                cwd=str(self.repo_root),
                input=input_bytes,
                capture_output=True,
                timeout=120,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise CoordinationError(f"git {' '.join(args)} failed to run: {exc}") from exc

    def _out(self, proc: subprocess.CompletedProcess[bytes], context: str) -> str:
        if proc.returncode != 0:
            detail = proc.stderr.decode("utf-8", errors="replace").strip()[:500]
            raise CoordinationError(f"{context} failed (git exit {proc.returncode}): {detail}")
        return proc.stdout.decode("utf-8").strip()

    def read(self) -> tuple[dict[str, Any], str]:
        ls = self._git("ls-remote", "--heads", self.remote, f"refs/heads/{self.branch}")
        lines = self._out(ls, f"git ls-remote {self.remote} refs/heads/{self.branch}").splitlines()
        if not lines:
            return initial_state(), ""
        parts = lines[0].split()
        if len(parts) < 2:
            raise CoordinationError(f"malformed ls-remote line for coordination state branch: {lines[0]!r}")
        ref_sha = _require_sha(parts[0], "coordination state ref SHA")
        fetch = self._git("fetch", "--no-tags", self.remote, f"+refs/heads/{self.branch}:refs/remotes/{self.remote}/{self.branch}")
        self._out(fetch, "fetch coordination state branch")
        show = self._git("show", f"refs/remotes/{self.remote}/{self.branch}:{self.path_in_branch}")
        if show.returncode != 0:
            detail = show.stderr.decode("utf-8", errors="replace").strip()[:300]
            raise CoordinationError(f"coordination state branch exists but {self.path_in_branch!r} cannot be read: {detail}")
        raw = show.stdout
        if len(raw) > MAX_STATE_BYTES:
            raise CoordinationError("coordination state exceeds maximum size")
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise CoordinationError(f"coordination state is malformed: {exc}") from exc
        return _validate_state(data), ref_sha

    def write(self, state: Mapping[str, Any], expected_ref: str) -> str:
        value = _validate_state(state)
        data = (json.dumps(value, sort_keys=True, indent=2) + "\n").encode("utf-8")
        blob = self._out(self._git("hash-object", "-w", "--stdin", input_bytes=data), "hash-object coordination state")
        tree_input = f"100644 blob {blob}\t{self.path_in_branch}\n".encode()
        tree = self._out(self._git("mktree", input_bytes=tree_input), "mktree coordination state")
        args = ["commit-tree", tree]
        if expected_ref:
            args.extend(["-p", expected_ref])
        args.extend(["-m", "release_coordination: update lock/transaction state"])
        commit = self._out(self._git(*args), "commit-tree coordination state")
        _require_sha(commit, "coordination state commit")
        lease = f"--force-with-lease=refs/heads/{self.branch}:{expected_ref}"
        push = self._git("push", lease, self.remote, f"{commit}:refs/heads/{self.branch}")
        if push.returncode != 0:
            detail = push.stderr.decode("utf-8", errors="replace").strip()[:500]
            raise LockContentionError(f"coordination state compare-and-swap rejected: {detail}")
        return commit


Store = LocalFileStore | GitStateStore


def _make_store(args: argparse.Namespace) -> Store:
    state_file = getattr(args, "state_file", None) or os.environ.get("RELEASE_COORDINATION_STATE_FILE")
    if state_file:
        return LocalFileStore(state_file)
    return GitStateStore(
        getattr(args, "repo_root", "."),
        remote=getattr(args, "remote", "origin"),
        branch=getattr(args, "state_branch", STATE_BRANCH),
        path_in_branch=getattr(args, "path_in_branch", STATE_PATH),
    )


def _read(store: Store) -> tuple[dict[str, Any], str]:
    with store.locked():
        return store.read()


def _mutate(store: Store, operation: Callable[[dict[str, Any]], dict[str, Any]]) -> dict[str, Any]:
    with store.locked():
        state, ref = store.read()
        updated = operation(state)
        store.write(updated, ref)
        return updated


# ---------------------------------------------------------------------------
# Lock commands
# ---------------------------------------------------------------------------


def acquire_lock(store: Store, *, owner: str, operation: str, token_file: str | Path | None = None) -> dict[str, Any]:
    with store.locked():
        state, ref = store.read()
        updated = acquire_in_state(state, owner=owner, operation=operation)
        try:
            new_ref = store.write(updated, ref)
        except LockContentionError as exc:
            raise LockContentionError(f"coordination lock unavailable: {exc}") from exc
        lock = updated["lock"]
        if token_file:
            path = Path(token_file)
            path.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write(path, (lock["token"] + "\n").encode("utf-8"))
        return {"token": lock["token"], "state_ref": new_ref, "operation": operation, "owner": owner}


def _read_token(token_file: str | Path | None, explicit: str | None) -> str:
    if explicit:
        return explicit.strip()
    if token_file:
        raw = Path(token_file).read_text(encoding="utf-8").strip()
        if raw:
            return raw
    raise CoordinationError("coordination lock token is required")


def release_lock(store: Store, *, token: str, outcome: str) -> dict[str, Any]:
    with store.locked():
        state, ref = store.read()
        updated = release_in_state(state, token=token, outcome=outcome)
        try:
            new_ref = store.write(updated, ref)
        except LockContentionError as exc:
            # The lock may still be held remotely; never report released.
            raise AmbiguousOperationError(f"could not prove lock release: {exc}") from exc
        return {"state_ref": new_ref, "outcome": outcome}


def mark_ambiguous(store: Store, *, token: str, reason: str) -> dict[str, Any]:
    with store.locked():
        state, ref = store.read()
        updated = mark_ambiguous_in_state(state, token=token, reason=reason)
        try:
            new_ref = store.write(updated, ref)
        except LockContentionError as exc:
            raise AmbiguousOperationError(f"could not persist ambiguous outcome; lock remains held: {exc}") from exc
        return {"state_ref": new_ref, "status": AMBIGUOUS}


# ---------------------------------------------------------------------------
# Authorised marker service
# ---------------------------------------------------------------------------


def _require_authorized() -> None:
    if os.environ.get("RELEASE_COORDINATION_AUTHORIZED") != "1":
        raise CoordinationError("release marker mutation is restricted to the authorised release-coordination service operation")


def _marker_remote() -> str:
    remote = os.environ.get("RELEASE_MARKER_REMOTE", "").strip()
    token = os.environ.get("RELEASE_MARKER_TOKEN", "").strip()
    if remote:
        if token and "x-access-token:" not in remote and remote.startswith("https://"):
            return remote.replace("https://", f"https://x-access-token:{token}@", 1)
        return remote
    if not token:
        raise CoordinationError("RELEASE_MARKER_TOKEN is missing or empty; refusing to push or delete the ruleset-protected release marker refs")
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    if not repo:
        raise CoordinationError("GITHUB_REPOSITORY is missing; cannot resolve the release marker remote")
    return f"https://x-access-token:{token}@github.com/{repo}.git"


def _marker_git(repo_root: str | Path, args: Sequence[str], *, input_bytes: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        return subprocess.run(
            ["git", "-c", "http.https://github.com/.extraheader=", *args],
            cwd=str(Path(repo_root).resolve()),
            input=input_bytes,
            capture_output=True,
            timeout=120,
            check=False,
            env=env,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise AmbiguousOperationError(f"marker git command failed to run: {exc}") from exc


def _plain_git(repo_root: str | Path, args: Sequence[str]) -> None:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(Path(repo_root).resolve()),
            capture_output=True,
            timeout=120,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise CoordinationError(f"git {' '.join(args)} failed to run: {exc}") from exc
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", errors="replace").strip()[:300]
        raise CoordinationError(f"git {' '.join(args)} failed: {detail or 'no error output'}")


def _remote_ref_sha(repo_root: str | Path, remote: str, ref: str) -> str | None:
    """Return remote marker branch head SHA, None when proven absent, error unknown."""
    try:
        proc = subprocess.run(
            ["git", "ls-remote", "--exit-code", remote, f"refs/heads/{ref}"],
            cwd=str(Path(repo_root).resolve()),
            capture_output=True,
            timeout=120,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise AmbiguousOperationError(f"could not query {ref} on the marker remote: {exc}") from exc
    if proc.returncode == 2:
        return None
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", errors="replace").strip()[:300]
        raise AmbiguousOperationError(f"could not query {ref} on the marker remote: {detail or 'no error output'}")
    out = proc.stdout.decode("utf-8", errors="replace").strip().splitlines()
    if not out:
        return None
    parts = out[0].split()
    if len(parts) < 2 or parts[1] != f"refs/heads/{ref}":
        raise AmbiguousOperationError(f"malformed ls-remote response for {ref}: {out[0]!r}")
    return _require_sha(parts[0], f"{ref} remote SHA")


def _verify_marker_state(repo_root: str | Path, remote: str, expectations: Mapping[str, str | None]) -> None:
    for ref, expected in expectations.items():
        actual = _remote_ref_sha(repo_root, remote, ref)
        if expected is None:
            if actual is not None:
                raise AmbiguousOperationError(f"marker {ref} still exists at {actual} after delete")
        elif actual != expected:
            raise AmbiguousOperationError(f"marker {ref} readback {actual!r} does not equal expected {expected}")


def _push_marker(repo_root: str | Path, args: Sequence[str]) -> subprocess.CompletedProcess[bytes]:
    remote = _marker_remote()
    return _marker_git(repo_root, ["push", remote, *args])


def _set_marker_locked(
    repo_root: str | Path,
    *,
    ref: str,
    sha: str,
    mode: str,
) -> None:
    _plain_git(repo_root, ["branch", "-f", ref, sha])
    if mode == "create-only":
        proc = _push_marker(repo_root, [f"--force-with-lease=refs/heads/{ref}:", f"refs/heads/{ref}:refs/heads/{ref}"])
    elif mode == "force":
        proc = _push_marker(repo_root, [f"refs/heads/{ref}:refs/heads/{ref}", "--force"])
    else:
        raise CoordinationError(f"unsupported marker set mode {mode!r}")
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", errors="replace").strip()[:300]
        raise CoordinationError(f"could not update {ref}: {detail or 'push rejected'}")


def _delete_marker_locked(repo_root: str | Path, *, ref: str) -> None:
    proc = _push_marker(repo_root, ["--delete", f"refs/heads/{ref}"])
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", errors="replace").strip()[:300]
        raise CoordinationError(f"could not delete refs/heads/{ref}: {detail or 'push rejected'}")


def _marker_lock_operation(store: Store, *, owner: str, operation: str = OPERATION_MARKER) -> tuple[str, str]:
    result = acquire_lock(store, owner=owner, operation=operation)
    return result["token"], result["state_ref"]


def marker_set(
    store: Store,
    *,
    repo_root: str | Path,
    ref: str,
    sha: str,
    mode: str,
    owner: str,
) -> dict[str, Any]:
    _require_authorized()
    ref = _require_ref(ref)
    sha = _require_sha(sha, "marker sha")
    token, _ = _marker_lock_operation(store, owner=owner)
    try:
        _set_marker_locked(repo_root, ref=ref, sha=sha, mode=mode)
        _verify_marker_state(repo_root, os.environ.get("RELEASE_MARKER_REMOTE") or _marker_remote(), {ref: sha})
    except CoordinationError as exc:
        if isinstance(exc, AmbiguousOperationError):
            _mark_ambiguous_best_effort(store, token=token, reason=str(exc))
        else:
            _release_best_effort(store, token=token, outcome="failure-restored")
        raise

    def update(state: dict[str, Any]) -> dict[str, Any]:
        if ref == FREEZE_REF:
            state["freeze"] = {"status": "present", "sha": sha}
        value = release_in_state(state, token=token, outcome="success")
        _append_event(value, "marker_set", ref=ref, sha=sha, mode=mode)
        return value

    updated = _mutate(store, update)
    return {"ref": ref, "sha": sha, "revision": updated["revision"]}


def marker_delete(
    store: Store,
    *,
    repo_root: str | Path,
    ref: str,
    owner: str,
) -> dict[str, Any]:
    _require_authorized()
    ref = _require_ref(ref)
    token, _ = _marker_lock_operation(store, owner=owner)
    try:
        _delete_marker_locked(repo_root, ref=ref)
        _verify_marker_state(repo_root, os.environ.get("RELEASE_MARKER_REMOTE") or _marker_remote(), {ref: None})
    except CoordinationError as exc:
        if isinstance(exc, AmbiguousOperationError):
            _mark_ambiguous_best_effort(store, token=token, reason=str(exc))
        else:
            _release_best_effort(store, token=token, outcome="failure-restored")
        raise

    def update(state: dict[str, Any]) -> dict[str, Any]:
        if ref == FREEZE_REF:
            state["freeze"] = {"status": "absent", "sha": None}
        value = release_in_state(state, token=token, outcome="success")
        _append_event(value, "marker_deleted", ref=ref)
        return value

    updated = _mutate(store, update)
    return {"ref": ref, "deleted": True, "revision": updated["revision"]}


def _local_branch_sha(repo_root: str | Path, ref: str) -> str:
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--verify", f"refs/heads/{ref}^{{commit}}"],
            cwd=str(Path(repo_root).resolve()),
            capture_output=True,
            timeout=120,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise CoordinationError(f"could not resolve local marker branch {ref}: {exc}") from exc
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", errors="replace").strip()[:300]
        raise CoordinationError(f"local marker branch {ref} does not resolve: {detail or 'missing'}")
    return _require_sha(proc.stdout.decode("utf-8").strip(), f"local {ref} SHA")


def _parse_marker_push_argv(argv: Sequence[str]) -> tuple[list[str], list[str]]:
    raw = list(argv)
    if raw and raw[0] == "--":
        raw = raw[1:]
    if not raw or raw[0] != "push":
        raise CoordinationError("release coordination marker service only accepts marker push operations")
    push_args = raw[1:]
    if not push_args:
        raise CoordinationError("marker push has no arguments")
    return raw, push_args


def _normalise_marker_remote(remote: str) -> str:
    """Normalise a marker remote for comparison, ignoring embedded HTTPS userinfo."""
    return re.sub(r"^(https?://)[^/@]+@", r"\1", remote)


def _validate_marker_push_target(push_args: Sequence[str], expected_remote: str) -> list[str]:
    """Validate the push target and rewrite it to the service-resolved remote."""
    remote_index = next(
        (index for index, token in enumerate(push_args) if not token.startswith("-") and not token.startswith(_REF_PREFIX)),
        None,
    )
    if remote_index is None:
        raise CoordinationError("marker push has no remote")
    if _normalise_marker_remote(push_args[remote_index]) != _normalise_marker_remote(expected_remote):
        raise CoordinationError("marker push target does not match the authorised release marker remote")
    rewritten = list(push_args)
    rewritten[remote_index] = expected_remote
    return rewritten


def _resolve_marker_push_refspec(
    push_args: Sequence[str],
    repo_root: str | Path,
    *,
    delete_mode: bool,
) -> tuple[str, str | None]:
    refspec = next((token for token in push_args if token.startswith(_REF_PREFIX)), None)
    if refspec is None:
        raise CoordinationError("marker push has no refspec")
    if delete_mode:
        return _require_ref(refspec.removeprefix(_REF_PREFIX)), None
    source, sep, target = refspec.partition(":")
    if not sep or source != target or not source.startswith(_REF_PREFIX):
        raise CoordinationError(f"unsupported marker refspec {refspec!r}")
    ref = _require_ref(source.removeprefix(_REF_PREFIX))
    return ref, _local_branch_sha(repo_root, ref)


def _raise_marker_push_failure(
    repo_root: str | Path,
    expected_remote: str,
    ref: str,
    original: str | None,
    stderr: bytes,
) -> None:
    detail = stderr.decode("utf-8", errors="replace").strip()[:300] or "push rejected"
    after_fail = _remote_ref_sha(repo_root, expected_remote, ref)
    if after_fail == original:
        raise CoordinationError(f"could not update refs/heads/{ref}: {detail}")
    raise AmbiguousOperationError(f"marker push for {ref} failed with unknown readback (before={original!r}, after={after_fail!r}): {detail}")


def _verify_marker_push_readback(
    *,
    ref: str,
    expected_sha: str | None,
    original: str | None,
    after: str | None,
) -> None:
    if after == expected_sha:
        return
    if after == original:
        raise CoordinationError(f"marker push for {ref} reported success but the remote ref did not change")
    raise AmbiguousOperationError(f"marker push for {ref} readback {after!r} does not match expected {expected_sha!r}")


def _push_and_verify_marker(
    repo_root: str | Path,
    expected_remote: str,
    *,
    ref: str,
    expected_sha: str | None,
    raw: Sequence[str],
) -> None:
    original = _remote_ref_sha(repo_root, expected_remote, ref)
    push = _marker_git(repo_root, raw)
    if push.returncode != 0:
        _raise_marker_push_failure(repo_root, expected_remote, ref, original, push.stderr)
    after = _remote_ref_sha(repo_root, expected_remote, ref)
    _verify_marker_push_readback(ref=ref, expected_sha=expected_sha, original=original, after=after)


def marker_git_service(
    store: Store,
    *,
    repo_root: str | Path,
    argv: Sequence[str],
    owner: str,
) -> dict[str, Any]:
    """Authorised wrapper for workflow ``marker_git push ...`` invocations.

    Only the two release marker refs may be pushed/deleted, under the durable
    coordination lock, with remote read-back proving the outcome before unlock.
    """
    _require_authorized()
    raw, push_args = _parse_marker_push_argv(argv)
    expected_remote = _marker_remote()
    push_args = _validate_marker_push_target(push_args, expected_remote)
    raw = [raw[0], *push_args]
    delete_mode = "--delete" in push_args
    ref, expected_sha = _resolve_marker_push_refspec(push_args, repo_root, delete_mode=delete_mode)
    token, _ = _marker_lock_operation(store, owner=owner)
    try:
        _push_and_verify_marker(repo_root, expected_remote, ref=ref, expected_sha=expected_sha, raw=raw)
    except CoordinationError as exc:
        if isinstance(exc, AmbiguousOperationError):
            _mark_ambiguous_best_effort(store, token=token, reason=str(exc))
        else:
            _release_best_effort(store, token=token, outcome="failure")
        raise

    def update(state: dict[str, Any]) -> dict[str, Any]:
        if ref == FREEZE_REF:
            state["freeze"] = {"status": "absent" if expected_sha is None else "present", "sha": expected_sha}
        value = release_in_state(state, token=token, outcome="success")
        _append_event(value, "marker_service", ref=ref, sha=expected_sha, deleted=expected_sha is None)
        return value

    updated = _mutate(store, update)
    return {"ref": ref, "sha": expected_sha, "revision": updated["revision"]}


def _mark_ambiguous_best_effort(store: Store, *, token: str, reason: str) -> None:
    with contextlib.suppress(CoordinationError):
        mark_ambiguous(store, token=token, reason=reason)


def _release_best_effort(store: Store, *, token: str, outcome: str) -> None:
    with contextlib.suppress(CoordinationError):
        release_lock(store, token=token, outcome=outcome)


# ---------------------------------------------------------------------------
# Promote publication transaction
# ---------------------------------------------------------------------------


def promote_begin(
    store: Store,
    *,
    repo_root: str | Path,
    owner: str,
    version: str,
    target_sha: str,
    promote_pr: int,
    promote_head: str,
    hold_ref_sha: str | None,
) -> dict[str, Any]:
    """Record intent + pinned PR hold, thaw freeze, release lock before waiting."""
    _require_authorized()
    target_sha = _require_sha(target_sha, "target_sha")
    promote_head = _require_sha(promote_head, "promote_head")
    promote_pr = _require_pr(promote_pr)
    token, _ = _marker_lock_operation(store, owner=owner, operation=OPERATION_PROMOTE)
    try:
        # Durable publication intent and exclusive promote PR hold are persisted
        # BEFORE any thawing marker mutation.
        def record_intent(state: dict[str, Any]) -> dict[str, Any]:
            return begin_publication_in_state(
                state,
                token=token,
                version=version,
                target_sha=target_sha,
                promote_pr=promote_pr,
                promote_head=promote_head,
            )

        _mutate(store, record_intent)
        marker_remote = os.environ.get("RELEASE_MARKER_REMOTE") or _marker_remote()
        hold_sha = hold_ref_sha or target_sha
        _require_sha(hold_sha, "hold_ref_sha")
        # Prepare the temporary hold branch locally and push it create-only.
        _plain_git(repo_root, ["branch", "-f", HOLD_REF, hold_sha])
        _set_marker_locked(repo_root, ref=HOLD_REF, sha=hold_sha, mode="create-only")
        # Thaw only after the hold is verified present.
        _verify_marker_state(repo_root, marker_remote, {HOLD_REF: hold_sha})
        _delete_marker_locked(repo_root, ref=FREEZE_REF)
        _verify_marker_state(repo_root, marker_remote, {FREEZE_REF: None, HOLD_REF: hold_sha})
    except CoordinationError as exc:
        if isinstance(exc, AmbiguousOperationError):
            _mark_ambiguous_best_effort(store, token=token, reason=str(exc))
        else:
            _release_best_effort(store, token=token, outcome="failure-restored")
        raise

    def finish(state: dict[str, Any]) -> dict[str, Any]:
        state["freeze"] = {"status": "absent", "sha": None}
        value = release_in_state(state, token=token, outcome="success")
        _append_event(value, "promotion_thawed", version=version, target_sha=target_sha, promote_pr=promote_pr)
        return value

    # The lock is released BEFORE the workflow waits for the promote PR.
    updated = _mutate(store, finish)
    return {
        "version": version,
        "target_sha": target_sha,
        "promote_pr": promote_pr,
        "promote_head": promote_head,
        "lock": updated["lock"],
        "revision": updated["revision"],
    }


def promote_complete(
    store: Store,
    *,
    repo_root: str | Path,
    owner: str,
    version: str,
    promote_pr: int,
    promote_head: str,
    freeze_sha: str,
) -> dict[str, Any]:
    """Reacquire the lock to land: re-establish freeze and clear the hold."""
    _require_authorized()
    freeze_sha = _require_sha(freeze_sha, "freeze_sha")
    token, _ = _marker_lock_operation(store, owner=owner, operation=OPERATION_PROMOTE)
    try:
        state, _ref = _read(store)
        intent = state.get("publication_intent")
        if not isinstance(intent, dict) or intent.get("status") != PENDING:
            raise CoordinationError("no active publication intent to complete")
        if intent.get("version") != version:
            raise CoordinationError("publication intent version mismatch")
        promote = state.get("promote_pr")
        if not isinstance(promote, dict) or promote.get("number") != promote_pr or promote.get("head_sha") != promote_head:
            raise CoordinationError("promotion completion does not match the pinned promote PR/head")
        marker_remote = os.environ.get("RELEASE_MARKER_REMOTE") or _marker_remote()
        _plain_git(repo_root, ["branch", "-f", FREEZE_REF, freeze_sha])
        _set_marker_locked(repo_root, ref=FREEZE_REF, sha=freeze_sha, mode="force")
        _verify_marker_state(repo_root, marker_remote, {FREEZE_REF: freeze_sha})
        if _remote_ref_sha(repo_root, marker_remote, HOLD_REF) is not None:
            _delete_marker_locked(repo_root, ref=HOLD_REF)
        _verify_marker_state(repo_root, marker_remote, {FREEZE_REF: freeze_sha, HOLD_REF: None})
    except CoordinationError as exc:
        if isinstance(exc, AmbiguousOperationError):
            _mark_ambiguous_best_effort(store, token=token, reason=str(exc))
        else:
            _release_best_effort(store, token=token, outcome="failure-restored")
        raise

    def finish(state: dict[str, Any]) -> dict[str, Any]:
        state["freeze"] = {"status": "present", "sha": freeze_sha}
        value = release_in_state(state, token=token, outcome="success")
        _append_event(value, "promotion_completed", version=version, freeze_sha=freeze_sha)
        return value

    updated = _mutate(store, finish)
    return {"version": version, "freeze_sha": freeze_sha, "lock": updated["lock"], "revision": updated["revision"]}


def promote_restore(
    store: Store,
    *,
    repo_root: str | Path,
    owner: str,
    restore_sha: str,
) -> dict[str, Any]:
    """Reacquire lock to restore the freeze after a failed promotion."""
    _require_authorized()
    restore_sha = _require_sha(restore_sha, "restore_sha")
    token, _ = _marker_lock_operation(store, owner=owner, operation=OPERATION_PROMOTE)
    try:
        marker_remote = os.environ.get("RELEASE_MARKER_REMOTE") or _marker_remote()
        _plain_git(repo_root, ["branch", "-f", FREEZE_REF, restore_sha])
        _set_marker_locked(repo_root, ref=FREEZE_REF, sha=restore_sha, mode="force")
        _verify_marker_state(repo_root, marker_remote, {FREEZE_REF: restore_sha})
        if _remote_ref_sha(repo_root, marker_remote, HOLD_REF) is not None:
            _delete_marker_locked(repo_root, ref=HOLD_REF)
        _verify_marker_state(repo_root, marker_remote, {FREEZE_REF: restore_sha, HOLD_REF: None})
    except CoordinationError as exc:
        if isinstance(exc, AmbiguousOperationError):
            _mark_ambiguous_best_effort(store, token=token, reason=str(exc))
        else:
            _release_best_effort(store, token=token, outcome="failure-restored")
        raise

    def finish(state: dict[str, Any]) -> dict[str, Any]:
        state["freeze"] = {"status": "present", "sha": restore_sha}
        intent = state.get("publication_intent")
        if isinstance(intent, dict) and intent.get("status") == PENDING:
            intent["status"] = RESTORED
            intent["restored_sha"] = restore_sha
            intent["restored_at"] = _now()
        promote = state.get("promote_pr")
        if isinstance(promote, dict) and promote.get("status") == PENDING:
            promote["status"] = RESTORED
        value = release_in_state(state, token=token, outcome="failure-restored")
        _append_event(value, "promotion_restored", restore_sha=restore_sha)
        return value

    updated = _mutate(store, finish)
    return {"restore_sha": restore_sha, "lock": updated["lock"], "revision": updated["revision"]}


def cancel_promotion(
    store: Store,
    *,
    repo_root: str | Path,
    owner: str,
    reason: str,
    restore_sha: str | None,
) -> dict[str, Any]:
    """Explicit durable cancellation transaction restoring the freeze."""
    _require_authorized()
    token, _ = _marker_lock_operation(store, owner=owner, operation=OPERATION_CANCEL)
    try:
        state, _ref = _read(store)
        intent = state.get("publication_intent")
        target = restore_sha
        if target is None and isinstance(intent, dict):
            target = intent.get("target_sha")
        marker_remote = os.environ.get("RELEASE_MARKER_REMOTE") or _marker_remote()
        if target is not None:
            target = _require_sha(target, "restore_sha")
            _plain_git(repo_root, ["branch", "-f", FREEZE_REF, target])
            _set_marker_locked(repo_root, ref=FREEZE_REF, sha=target, mode="force")
            _verify_marker_state(repo_root, marker_remote, {FREEZE_REF: target})
        if _remote_ref_sha(repo_root, marker_remote, HOLD_REF) is not None:
            _delete_marker_locked(repo_root, ref=HOLD_REF)
    except CoordinationError as exc:
        if isinstance(exc, AmbiguousOperationError):
            _mark_ambiguous_best_effort(store, token=token, reason=str(exc))
        else:
            _release_best_effort(store, token=token, outcome="failure-restored")
        raise

    def finish(state: dict[str, Any]) -> dict[str, Any]:
        return cancel_in_state(state, token=token, reason=reason, restore_sha=target)

    updated = _mutate(store, finish)
    return {"status": CANCELLED, "reason": reason, "restored_sha": target, "lock": updated["lock"]}


# ---------------------------------------------------------------------------
# Watchdog/startup reconcile
# ---------------------------------------------------------------------------

_RECONCILE_RESTORE_NEEDED = "restore-freeze-and-alert"


def reconcile(
    store: Store,
    *,
    mode: str,
    observed_freeze: str,
    max_lock_seconds: int = MAX_LOCK_SECONDS_DEFAULT,
    repo_root: str | Path | None = None,
    restore_marker: bool = False,
) -> dict[str, Any]:
    """Reconcile under the lock; restore freeze/alert only, never authorise."""
    _require_authorized()
    with store.locked():
        state, ref = store.read()
        updated, action = reconcile_in_state(
            state,
            observed_freeze=observed_freeze,
            mode=mode,
            max_lock_seconds=max_lock_seconds,
        )
        needs_restore = action == _RECONCILE_RESTORE_NEEDED
        restored_sha = None
        if needs_restore:
            intent = updated.get("publication_intent") or {}
            restored_sha = intent.get("target_sha")
            if restore_marker:
                if repo_root is None:
                    raise CoordinationError("marker restoration requires a repository root")
                try:
                    reconcile_restore_marker(repo_root, restore_sha=str(restored_sha))
                except CoordinationError as exc:
                    # Restoration failed/unknown: do not persist reconciliation
                    # or release the lock; fail closed.
                    raise AmbiguousOperationError(f"reconcile could not restore release-freeze: {exc}") from exc
        if updated != state:
            try:
                new_ref = store.write(updated, ref)
            except LockContentionError as exc:
                raise AmbiguousOperationError(f"could not persist reconciliation: {exc}") from exc
        else:
            new_ref = ref
    return {
        "action": action,
        "restored_sha": restored_sha,
        "state_ref": new_ref,
        "authorized": False,
        "resumed": False,
        "published": False,
        "thawed": False,
        "blocked": action == BLOCKED,
    }


def _commit_available_locally(repo_root: str | Path, sha: str) -> bool:
    try:
        proc = subprocess.run(
            ["git", "cat-file", "-e", f"{sha}^{{commit}}"],
            cwd=str(Path(repo_root).resolve()),
            capture_output=True,
            timeout=120,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise CoordinationError(f"could not check local commit {sha}: {exc}") from exc
    return proc.returncode == 0


def _ensure_restore_commit(repo_root: str | Path, restore_sha: str, *, marker_remote: str) -> None:
    """Ensure ``restore_sha`` exists locally before creating the freeze branch.

    The merge-queue watchdog checks out main with ``fetch-depth: 1``, so an
    older RC commit recorded in ``publication_intent.target_sha`` is not
    present locally until it is fetched from the marker remote.
    """
    if _commit_available_locally(repo_root, restore_sha):
        return
    _plain_git(repo_root, ["fetch", "--no-tags", "--depth=1", marker_remote, restore_sha])
    if not _commit_available_locally(repo_root, restore_sha):
        raise CoordinationError(f"restore commit {restore_sha} is unavailable locally after fetching from the marker remote")


def reconcile_restore_marker(repo_root: str | Path, *, restore_sha: str) -> None:
    """Restore ONLY the release-freeze marker during reconcile (never thaw)."""
    _require_authorized()
    restore_sha = _require_sha(restore_sha, "restore_sha")
    marker_remote = os.environ.get("RELEASE_MARKER_REMOTE") or _marker_remote()
    _ensure_restore_commit(repo_root, restore_sha, marker_remote=marker_remote)
    _plain_git(repo_root, ["branch", "-f", FREEZE_REF, restore_sha])
    _set_marker_locked(repo_root, ref=FREEZE_REF, sha=restore_sha, mode="force")
    _verify_marker_state(repo_root, marker_remote, {FREEZE_REF: restore_sha})


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _write_output(path: str, pairs: Sequence[tuple[str, str]]) -> None:
    if not path:
        return
    with Path(path).open("a", encoding="utf-8") as handle:
        handle.writelines(f"{key}={value}\n" for key, value in pairs)


def _add_store_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--repo-root", default=".")
    parser.add_argument("--remote", default="origin")
    parser.add_argument("--state-branch", default=STATE_BRANCH)
    parser.add_argument("--path-in-branch", default=STATE_PATH)
    parser.add_argument("--state-file", default="")
    parser.add_argument("--github-output", default="")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Durable release/promotion/merge coordination (FAR-3477)")
    sub = parser.add_subparsers(dest="command", required=True)

    lock = sub.add_parser("lock", help="Acquire/release/ambiguate the durable coordination lock")
    lock_sub = lock.add_subparsers(dest="lock_command", required=True)
    acq = lock_sub.add_parser("acquire")
    _add_store_args(acq)
    acq.add_argument("--owner", required=True)
    acq.add_argument("--operation", choices=sorted(ALLOWED_OPERATIONS), required=True)
    acq.add_argument("--token-file", default="")
    rel = lock_sub.add_parser("release")
    _add_store_args(rel)
    rel.add_argument("--token-file", default="")
    rel.add_argument("--token", default="")
    rel.add_argument("--outcome", choices=["success", "failure-restored", "failure", "cancelled"], required=True)
    amb = lock_sub.add_parser("ambiguous")
    _add_store_args(amb)
    amb.add_argument("--token-file", default="")
    amb.add_argument("--token", default="")
    amb.add_argument("--reason", required=True)

    marker = sub.add_parser("marker", help="Authorised marker set/delete under the coordination lock")
    marker_sub = marker.add_subparsers(dest="marker_command", required=True)
    mset = marker_sub.add_parser("set")
    _add_store_args(mset)
    mset.add_argument("--ref", required=True)
    mset.add_argument("--sha", required=True)
    mset.add_argument("--mode", choices=["create-only", "force"], required=True)
    mset.add_argument("--owner", required=True)
    mdel = marker_sub.add_parser("delete")
    _add_store_args(mdel)
    mdel.add_argument("--ref", required=True)
    mdel.add_argument("--owner", required=True)
    mgit = marker_sub.add_parser("git", help="Authorised marker_git push ... bridge")
    _add_store_args(mgit)
    mgit.add_argument("--owner", default="marker-service")
    mgit.add_argument("argv", nargs=argparse.REMAINDER)

    pbegin = sub.add_parser("promote-begin")
    _add_store_args(pbegin)
    pbegin.add_argument("--owner", required=True)
    pbegin.add_argument("--version", required=True)
    pbegin.add_argument("--target-sha", required=True)
    pbegin.add_argument("--promote-pr", type=int, required=True)
    pbegin.add_argument("--promote-head", required=True)
    pbegin.add_argument("--hold-ref-sha", default="")

    pcomplete = sub.add_parser("promote-complete")
    _add_store_args(pcomplete)
    pcomplete.add_argument("--owner", required=True)
    pcomplete.add_argument("--version", required=True)
    pcomplete.add_argument("--promote-pr", type=int, required=True)
    pcomplete.add_argument("--promote-head", required=True)
    pcomplete.add_argument("--freeze-sha", required=True)
    pcomplete.add_argument("--hold-ref-sha", default="")

    prestore = sub.add_parser("promote-restore")
    _add_store_args(prestore)
    prestore.add_argument("--owner", required=True)
    prestore.add_argument("--restore-sha", required=True)

    cancel = sub.add_parser("cancel")
    _add_store_args(cancel)
    cancel.add_argument("--owner", required=True)
    cancel.add_argument("--reason", required=True)
    cancel.add_argument("--restore-sha", default="")

    recon = sub.add_parser("reconcile")
    _add_store_args(recon)
    recon.add_argument("--mode", choices=[OPERATION_WATCHDOG, OPERATION_STARTUP], required=True)
    recon.add_argument("--observed-freeze", choices=["present", "absent", UNKNOWN], required=True)
    recon.add_argument("--max-lock-seconds", type=int, default=MAX_LOCK_SECONDS_DEFAULT)
    recon.add_argument("--restore-marker", action="store_true", help="restore release-freeze when reconciliation proves it was thawed")

    validate = sub.add_parser("validate-merge")
    _add_store_args(validate)
    validate.add_argument("--token-file", default="")
    validate.add_argument("--token", default="")
    validate.add_argument("--pr-numbers", required=True, help="comma-separated PR numbers in the batch")
    validate.add_argument("--source-heads", default="", help="comma-separated number:sha entries")

    complete_merge = sub.add_parser("merge-complete")
    _add_store_args(complete_merge)
    complete_merge.add_argument("--token-file", default="")
    complete_merge.add_argument("--token", default="")
    complete_merge.add_argument("--pr-numbers", required=True)
    complete_merge.add_argument("--landing-commit", default="")

    standalone = sub.add_parser("authorize-standalone")
    _add_store_args(standalone)
    standalone.add_argument("--promote-pr", type=int, required=True)
    standalone.add_argument("--head-sha", required=True)

    return parser


def _parse_numbers(raw: str) -> list[int]:
    values: list[int] = []
    for raw_token in raw.split(","):
        token = raw_token.strip()
        if not token:
            continue
        try:
            values.append(int(token))
        except ValueError as exc:
            raise CoordinationError(f"invalid PR number {token!r}") from exc
    if not values:
        raise CoordinationError("no PR numbers supplied")
    return values


def _parse_source_heads(raw: str) -> dict[int, str]:
    heads: dict[int, str] = {}
    for raw_token in raw.split(","):
        token = raw_token.strip()
        if not token:
            continue
        number, sep, sha = token.partition(":")
        if not sep:
            raise CoordinationError(f"invalid source head entry {token!r}")
        heads[int(number)] = _require_sha(sha, "source head")
    return heads


def _cmd_lock(args: argparse.Namespace) -> int:
    store = _make_store(args)
    if args.lock_command == "acquire":
        acquire_lock(store, owner=args.owner, operation=args.operation, token_file=args.token_file or None)
        _write_output(args.github_output, [("locked", "true"), ("owner", args.owner), ("operation", args.operation)])
        print(f"release_coordination: lock acquired owner={args.owner} operation={args.operation}")
        return 0
    token = _read_token(args.token_file or None, args.token or None)
    if args.lock_command == "release":
        release_lock(store, token=token, outcome=args.outcome)
        print(f"release_coordination: lock released outcome={args.outcome}")
        return 0
    mark_ambiguous(store, token=token, reason=args.reason)
    print(f"release_coordination: lock marked ambiguous (still held): {args.reason}", file=sys.stderr)
    return 1


def _cmd_marker(args: argparse.Namespace) -> int:
    store = _make_store(args)
    if args.marker_command == "set":
        result = marker_set(store, repo_root=args.repo_root, ref=args.ref, sha=args.sha, mode=args.mode, owner=args.owner)
        print(f"release_coordination: marker {result['ref']} set to {result['sha']}")
    elif args.marker_command == "git":
        result = marker_git_service(store, repo_root=args.repo_root, argv=args.argv, owner=args.owner)
        if result["sha"] is None:
            print(f"release_coordination: marker {result['ref']} deleted")
        else:
            print(f"release_coordination: marker {result['ref']} set to {result['sha']}")
    else:
        result = marker_delete(store, repo_root=args.repo_root, ref=args.ref, owner=args.owner)
        print(f"release_coordination: marker {result['ref']} deleted")
    return 0


def _cmd_promote_begin(args: argparse.Namespace) -> int:
    store = _make_store(args)
    promote_begin(
        store,
        repo_root=args.repo_root,
        owner=args.owner,
        version=args.version,
        target_sha=args.target_sha,
        promote_pr=args.promote_pr,
        promote_head=args.promote_head,
        hold_ref_sha=args.hold_ref_sha or None,
    )
    _write_output(args.github_output, [("promotion_intent", PENDING), ("promote_pr", str(args.promote_pr))])
    print(f"release_coordination: publication intent recorded and freeze thawed for promote PR #{args.promote_pr}")
    return 0


def _cmd_promote_complete(args: argparse.Namespace) -> int:
    store = _make_store(args)
    promote_complete(
        store,
        repo_root=args.repo_root,
        owner=args.owner,
        version=args.version,
        promote_pr=args.promote_pr,
        promote_head=args.promote_head,
        freeze_sha=args.freeze_sha,
    )
    print(f"release_coordination: promotion completed; release-freeze re-established at {args.freeze_sha}")
    return 0


def _cmd_promote_restore(args: argparse.Namespace) -> int:
    store = _make_store(args)
    promote_restore(store, repo_root=args.repo_root, owner=args.owner, restore_sha=args.restore_sha)
    print(f"release_coordination: release-freeze restored at {args.restore_sha}")
    return 0


def _cmd_cancel(args: argparse.Namespace) -> int:
    store = _make_store(args)
    result = cancel_promotion(
        store,
        repo_root=args.repo_root,
        owner=args.owner,
        reason=args.reason,
        restore_sha=args.restore_sha or None,
    )
    print(f"release_coordination: promotion cancelled; restore={result['restored_sha'] or 'none'}")
    return 0


def _cmd_reconcile(args: argparse.Namespace) -> int:
    store = _make_store(args)
    result = reconcile(
        store,
        mode=args.mode,
        observed_freeze=args.observed_freeze,
        max_lock_seconds=args.max_lock_seconds,
        repo_root=args.repo_root,
        restore_marker=args.restore_marker,
    )
    _write_output(
        args.github_output,
        [
            ("reconcile_action", result["action"]),
            ("reconcile_blocked", "true" if result["blocked"] else "false"),
            ("restored_sha", result["restored_sha"] or ""),
        ],
    )
    print(f"release_coordination: reconcile action={result['action']} authorized=false resumed=false published=false thawed=false")
    if result["blocked"]:
        print("::error::release coordination state is blocked; freeze restored/alerted only, never authorised or resumed", file=sys.stderr)
        return 1
    return 0


def _cmd_validate_merge(args: argparse.Namespace) -> int:
    store = _make_store(args)
    token = _read_token(args.token_file or None, args.token or None)
    state, _ref = _read(store)
    _require_active_lock(state, token)
    numbers = _parse_numbers(args.pr_numbers)
    heads = _parse_source_heads(args.source_heads) if args.source_heads else None
    result = validate_merge_batch(state, pr_numbers=numbers, source_heads=heads)
    _write_output(
        args.github_output,
        [("validated", "true"), ("standalone_promote_pr", str(result["standalone_promote_pr"] or ""))],
    )
    print(f"release_coordination: merge batch validated ({numbers}); standalone_promote_pr={result['standalone_promote_pr']}")
    return 0


def _cmd_merge_complete(args: argparse.Namespace) -> int:
    store = _make_store(args)
    token = _read_token(args.token_file or None, args.token or None)
    numbers = _parse_numbers(args.pr_numbers)
    landing = args.landing_commit or None

    def update(state: dict[str, Any]) -> dict[str, Any]:
        return mark_publication_landed_in_state(state, token=token, pr_numbers=numbers, landing_commit=landing)

    updated = _mutate(store, update)
    print(f"release_coordination: merge completion recorded for {numbers}; intent={updated.get('publication_intent', {}) and updated['publication_intent'].get('status')}")
    return 0


def _cmd_authorize_standalone(args: argparse.Namespace) -> int:
    store = _make_store(args)
    state, _ref = _read(store)
    authorize_standalone_landing(state, pr_number=args.promote_pr, head_sha=args.head_sha)
    _write_output(args.github_output, [("authorized", "true"), ("promote_pr", str(args.promote_pr))])
    print(f"release_coordination: standalone landing authorised for pinned promote PR #{args.promote_pr}")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    handlers: dict[str, Callable[[argparse.Namespace], int]] = {
        "lock": _cmd_lock,
        "marker": _cmd_marker,
        "promote-begin": _cmd_promote_begin,
        "promote-complete": _cmd_promote_complete,
        "promote-restore": _cmd_promote_restore,
        "cancel": _cmd_cancel,
        "reconcile": _cmd_reconcile,
        "validate-merge": _cmd_validate_merge,
        "merge-complete": _cmd_merge_complete,
        "authorize-standalone": _cmd_authorize_standalone,
    }
    try:
        return handlers[args.command](args)
    except (CoordinationError, OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"::error::release_coordination: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
