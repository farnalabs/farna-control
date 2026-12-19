#!/usr/bin/env python3
"""Durable merge-train batch manifest, source reservations and crash recovery.

FAR-3470 (ADR 074). This module is the single source of truth for which pull
request revisions a merge-train batch has reserved, validated, repaired, landed
or released. It is deliberately dependency-free (standard library only) so the
merge-queue workflow can call it directly and the state machine can be tested
without GitHub, git or a network unless a test opts into the git store.

Durable store
=============

The manifest is strict JSON:

    {
      "schema_version": 1,
      "revision": 0,
      "batches": { "<batch_id>": { ...batch record... } },
      "artefacts": { "<pr_number>": { ...batch-artefact record... } }
    }

A batch record holds the base main SHA, 1..8 admitted source revisions pinned
to their reviewed commit SHAs (``head_sha``), each source's squash commit, the
combined batch head, bounded validation attempts, the repair commit, the
approval binding the exact combined batch head and the final landing commit.
Transitions are idempotent and confined to one locked writer transaction; a
missing, malformed, partial or internally inconsistent manifest is rejected
(fail closed) rather than interpreted.

In CI the manifest lives on a dedicated state branch, updated under the
workflow-level ``merge-queue`` concurrency lock with a force-with-lease
precondition (single writer). The ``fetch``/``reconcile``/``reserve``/
``record-*``/``abort`` subcommands implement that store; the pure functions
(``reserve_sources``, ``record_validation_attempt``, ``record_landing``,
``reconcile_state``, ``exclusion_reason``, ...) are what the admission and
eligibility scripts call.

Reservation and exclusion
=========================

Reservations are taken atomically before validation. A source PR is excluded
from admission while it is reserved by an active/uncertain/parked batch, when
its exact commit revision already landed (a newer head on the same source
branch is new work and must pass fresh eligibility and review), or when it is a
batch-artefact PR (recorded in the manifest or carrying the batch-artefact
branch prefix / label). Landed revisions are never re-admitted. Reservations
are released only by a confirmed abort, or for the sources a partially landed
batch excluded (recorded released, while the merged sources stay landed),
never by an unknown state.

Crash recovery
==============

``reconcile_state`` reconciles active/uncertain/landed batches against
observed landing commits before any new admission. It observes both the
merge-queue's per-PR squash commits on main (subject ending ``(#<PR>)``) and
ancestry of composed train commits. An active batch observed on main is marked
landed (idempotently, without a second reservation or landing); a partial
observation marks the merged sources landed and releases the rest. An active
batch with no live run and no landing evidence becomes ``uncertain`` and keeps
its reservations; unknown/conflicting state fails closed. A confirmed abort
releases reservations and marks associated artefacts abandoned.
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
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any, Self, cast

SCHEMA_VERSION = 1
MAX_SOURCES = 8
MAX_BATCHES = 256
MAX_ARTEFACTS = 512
MAX_VALIDATION_ATTEMPTS = 64
MAX_MANIFEST_BYTES = 512 * 1024
MAX_INPUT_BYTES = 1024 * 1024
MAX_REASON_LENGTH = 500
MAX_APPROVER_LENGTH = 128
MAX_ATTEMPT_KEY_LENGTH = 128
MAX_BATCH_ID_LENGTH = 128
GIT_TIMEOUT_SECONDS = 120
STATE_BRANCH_FILE = "batch_state.json"
DEFAULT_MAIN_REF = "origin/main"

#: Head-branch prefix reserved for batch automation branches (merge-queue.yml
#: names its temporary train branch ``merge-train-<run_id>``).
BATCH_BRANCH_PREFIX = "merge-train-"
#: Label identifying a PR that is itself a batch artefact, never a source.
BATCH_ARTEFACT_LABEL = "merge-train-artefact"

BATCH_ACTIVE = "active"
BATCH_UNCERTAIN = "uncertain"
BATCH_PARKED = "parked"
BATCH_LANDED = "landed"
BATCH_PARTIALLY_LANDED = "partially_landed"
BATCH_ABORTED = "aborted"
BATCH_STATUSES = frozenset({BATCH_ACTIVE, BATCH_UNCERTAIN, BATCH_PARKED, BATCH_LANDED, BATCH_PARTIALLY_LANDED, BATCH_ABORTED})
UNRESOLVED_BATCH_STATUSES = frozenset({BATCH_ACTIVE, BATCH_UNCERTAIN, BATCH_PARKED})
TERMINAL_BATCH_STATUSES = frozenset({BATCH_LANDED, BATCH_PARTIALLY_LANDED, BATCH_ABORTED})

SOURCE_RESERVED = "reserved"
SOURCE_VALIDATING = "validating"
SOURCE_REPAIRED = "repaired"
SOURCE_PARKED = "parked"
SOURCE_LANDED = "landed"
SOURCE_RELEASED = "released"
SOURCE_UNRESOLVED_STATES = frozenset({SOURCE_RESERVED, SOURCE_VALIDATING, SOURCE_REPAIRED, SOURCE_PARKED})
SOURCE_STATES = SOURCE_UNRESOLVED_STATES | frozenset({SOURCE_LANDED, SOURCE_RELEASED})

ATTEMPT_STARTED = "started"
ATTEMPT_PASSED = "passed"
ATTEMPT_FAILED = "failed"
ATTEMPT_PARKED = "parked"
ATTEMPT_UNCERTAIN = "uncertain"
ATTEMPT_OUTCOMES = frozenset({ATTEMPT_STARTED, ATTEMPT_PASSED, ATTEMPT_FAILED, ATTEMPT_PARKED, ATTEMPT_UNCERTAIN})

ARTEFACT_ACTIVE = "active"
ARTEFACT_ABANDONED = "abandoned"
ARTEFACT_STATUSES = frozenset({ARTEFACT_ACTIVE, ARTEFACT_ABANDONED})

_SHA_RE = re.compile(r"^[0-9a-f]{40}([0-9a-f]{24})?$")
_BATCH_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_STATE_FILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$")
_REMOTE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

MANIFEST_KEYS = frozenset({"schema_version", "revision", "batches", "artefacts"})
BATCH_KEYS = frozenset(
    {
        "batch_id",
        "status",
        "base_sha",
        "sources",
        "batch_head",
        "validation_attempts",
        "repair_commit",
        "approval",
        "landing_commit",
        "reason",
    }
)
SOURCE_KEYS = frozenset({"number", "head_sha", "squash_commit", "state"})
ATTEMPT_KEYS = frozenset({"attempt_key", "head_sha", "outcome"})
APPROVAL_KEYS = frozenset({"batch_head", "approver"})
ARTEFACT_KEYS = frozenset({"number", "head_sha", "batch_id", "status", "reason"})


class BatchStateError(Exception):
    """A batch-state operation could not be completed safely (fail closed)."""


class ManifestInvalidError(BatchStateError):
    """The manifest is malformed, partial, unknown or internally inconsistent."""


# ---------------------------------------------------------------------------
# Validation helpers
# ---------------------------------------------------------------------------


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _require_dict(value: object, field: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ManifestInvalidError(f"{field} must be a JSON object")
    return value


def _require_exact_keys(obj: Mapping[str, object], expected: frozenset[str], field: str) -> None:
    actual = set(obj.keys())
    if actual != expected:
        missing = sorted(expected - actual)
        extra = sorted(actual - expected)
        parts: list[str] = []
        if missing:
            parts.append(f"missing {missing}")
        if extra:
            parts.append(f"unknown {extra}")
        raise ManifestInvalidError(f"{field} has invalid keys ({'; '.join(parts)})")


def _require_str(value: object, field: str, *, max_length: int, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise ManifestInvalidError(f"{field} must be a string")
    if len(value) > max_length:
        raise ManifestInvalidError(f"{field} exceeds the maximum length {max_length}")
    if not allow_empty and not value:
        raise ManifestInvalidError(f"{field} must not be empty")
    return value


def _require_sha(value: object, field: str) -> str:
    if not isinstance(value, str) or not _SHA_RE.match(value):
        raise ManifestInvalidError(f"{field} must be a 40 or 64 character lowercase hex commit SHA")
    return value


def _optional_sha(value: object, field: str) -> str | None:
    if value is None:
        return None
    return _require_sha(value, field)


def _validate_batch_id(value: object, field: str = "batch_id") -> str:
    if not isinstance(value, str) or not _BATCH_ID_RE.match(value):
        raise ManifestInvalidError(f"{field} must match {_BATCH_ID_RE.pattern}")
    return value


def _validate_pr_number(value: object, field: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 1 or value > 2_147_483_647:
        raise ManifestInvalidError(f"{field} must be a positive 32-bit integer PR number")
    return value


def _validate_source(input_value: object, field: str) -> dict[str, Any]:
    source = _require_dict(input_value, field)
    _require_exact_keys(source, SOURCE_KEYS, field)
    number = _validate_pr_number(source["number"], f"{field}.number")
    head_sha = _require_sha(source["head_sha"], f"{field}.head_sha")
    squash_commit = _optional_sha(source["squash_commit"], f"{field}.squash_commit")
    state = source["state"]
    if not isinstance(state, str) or state not in SOURCE_STATES:
        raise ManifestInvalidError(f"{field}.state is not a recognised source state: {state!r}")
    return {"number": number, "head_sha": head_sha, "squash_commit": squash_commit, "state": state}


def _validate_attempt(input_value: object, field: str) -> dict[str, Any]:
    attempt = _require_dict(input_value, field)
    _require_exact_keys(attempt, ATTEMPT_KEYS, field)
    attempt_key = _require_str(attempt["attempt_key"], f"{field}.attempt_key", max_length=MAX_ATTEMPT_KEY_LENGTH)
    head_sha = _require_sha(attempt["head_sha"], f"{field}.head_sha")
    outcome = attempt["outcome"]
    if not isinstance(outcome, str) or outcome not in ATTEMPT_OUTCOMES:
        raise ManifestInvalidError(f"{field}.outcome is not a recognised validation outcome: {outcome!r}")
    return {"attempt_key": attempt_key, "head_sha": head_sha, "outcome": outcome}


def _validate_approval(value: object, field: str) -> dict[str, Any]:
    approval = _require_dict(value, field)
    _require_exact_keys(approval, APPROVAL_KEYS, field)
    batch_head = _require_sha(approval["batch_head"], f"{field}.batch_head")
    approver = _require_str(approval["approver"], f"{field}.approver", max_length=MAX_APPROVER_LENGTH)
    return {"batch_head": batch_head, "approver": approver}


def _validate_batch_sources(batch: Mapping[str, object], field: str) -> list[dict[str, Any]]:
    sources_raw = batch["sources"]
    if not isinstance(sources_raw, list) or not 1 <= len(sources_raw) <= MAX_SOURCES:
        raise ManifestInvalidError(f"{field}.sources must contain between 1 and {MAX_SOURCES} sources")
    sources = [_validate_source(item, f"{field}.sources[{index}]") for index, item in enumerate(sources_raw)]
    numbers = [source["number"] for source in sources]
    if len(set(numbers)) != len(numbers):
        raise ManifestInvalidError(f"{field}.sources contains duplicate PR numbers")
    head_shas = [source["head_sha"] for source in sources]
    if len(set(head_shas)) != len(head_shas):
        raise ManifestInvalidError(f"{field}.sources contains duplicate source revisions")
    return sources


def _validate_validation_attempts(batch: Mapping[str, object], field: str) -> list[dict[str, Any]]:
    attempts_raw = batch["validation_attempts"]
    if not isinstance(attempts_raw, list) or len(attempts_raw) > MAX_VALIDATION_ATTEMPTS:
        raise ManifestInvalidError(f"{field}.validation_attempts must be a list of at most {MAX_VALIDATION_ATTEMPTS} attempts")
    attempts = [_validate_attempt(item, f"{field}.validation_attempts[{index}]") for index, item in enumerate(attempts_raw)]
    attempt_keys = [attempt["attempt_key"] for attempt in attempts]
    if len(set(attempt_keys)) != len(attempt_keys):
        raise ManifestInvalidError(f"{field}.validation_attempts contains duplicate attempt keys")
    return attempts


def _require_landed_batch(field: str, source_states: set[str], landing_commit: str | None) -> None:
    if landing_commit is None:
        raise ManifestInvalidError(f"{field}: a landed batch must record landing_commit")
    if source_states != {SOURCE_LANDED}:
        raise ManifestInvalidError(f"{field}: a landed batch must have every source in state 'landed'")


def _require_partially_landed_batch(field: str, source_states: set[str], landing_commit: str | None) -> None:
    if landing_commit is None:
        raise ManifestInvalidError(f"{field}: a partially landed batch must record landing_commit")
    if SOURCE_LANDED not in source_states or not source_states <= {SOURCE_LANDED, SOURCE_RELEASED}:
        raise ManifestInvalidError(f"{field}: a partially landed batch must hold only landed or released sources, with at least one landed")
    if SOURCE_RELEASED not in source_states:
        raise ManifestInvalidError(f"{field}: a partially landed batch must release at least one unmerged source")


def _require_aborted_batch(field: str, source_states: set[str], landing_commit: str | None) -> None:
    if landing_commit is not None:
        raise ManifestInvalidError(f"{field}: an aborted batch must not carry a landing_commit")
    if source_states != {SOURCE_RELEASED}:
        raise ManifestInvalidError(f"{field}: an aborted batch must have every source released")


def _require_unresolved_batch(
    field: str,
    status: str,
    source_states: set[str],
    landing_commit: str | None,
) -> None:
    if landing_commit is not None:
        raise ManifestInvalidError(f"{field}: an unresolved batch must not carry a landing_commit")
    if not source_states <= SOURCE_UNRESOLVED_STATES:
        raise ManifestInvalidError(f"{field}: an unresolved batch cannot hold landed/released sources")
    if status == BATCH_PARKED and source_states != {SOURCE_PARKED}:
        raise ManifestInvalidError(f"{field}: a parked batch must have every source parked")
    if status == BATCH_ACTIVE and SOURCE_PARKED in source_states:
        raise ManifestInvalidError(f"{field}: an active batch cannot hold parked sources")


def _validate_batch_status(
    field: str,
    status: str,
    source_states: set[str],
    landing_commit: str | None,
) -> None:
    if status == BATCH_LANDED:
        _require_landed_batch(field, source_states, landing_commit)
    elif status == BATCH_PARTIALLY_LANDED:
        _require_partially_landed_batch(field, source_states, landing_commit)
    elif status == BATCH_ABORTED:
        _require_aborted_batch(field, source_states, landing_commit)
    else:
        _require_unresolved_batch(field, status, source_states, landing_commit)


def _validate_batch(batch_id_key: str, input_value: object) -> dict[str, Any]:
    field = f"batches[{batch_id_key!r}]"
    batch = _require_dict(input_value, field)
    _require_exact_keys(batch, BATCH_KEYS, field)
    batch_id = _validate_batch_id(batch["batch_id"], f"{field}.batch_id")
    if batch_id != batch_id_key:
        raise ManifestInvalidError(f"{field}.batch_id {batch_id!r} does not match its map key {batch_id_key!r}")
    status = batch["status"]
    if not isinstance(status, str) or status not in BATCH_STATUSES:
        raise ManifestInvalidError(f"{field}.status is not a recognised batch status: {status!r}")
    base_sha = _require_sha(batch["base_sha"], f"{field}.base_sha")
    sources = _validate_batch_sources(batch, field)
    batch_head = _optional_sha(batch["batch_head"], f"{field}.batch_head")
    attempts = _validate_validation_attempts(batch, field)
    repair_commit = _optional_sha(batch["repair_commit"], f"{field}.repair_commit")
    approval_raw = batch["approval"]
    approval = None if approval_raw is None else _validate_approval(approval_raw, f"{field}.approval")
    landing_commit = _optional_sha(batch["landing_commit"], f"{field}.landing_commit")
    reason = _require_str(batch["reason"], f"{field}.reason", max_length=MAX_REASON_LENGTH, allow_empty=True)

    if approval is not None and (batch_head is None or approval["batch_head"] != batch_head):
        raise ManifestInvalidError(f"{field}.approval must bind the exact recorded batch_head")

    _validate_batch_status(field, status, {source["state"] for source in sources}, landing_commit)
    return {
        "batch_id": batch_id,
        "status": status,
        "base_sha": base_sha,
        "sources": sources,
        "batch_head": batch_head,
        "validation_attempts": attempts,
        "repair_commit": repair_commit,
        "approval": approval,
        "landing_commit": landing_commit,
        "reason": reason,
    }


def _validate_artefact(key: str, input_value: object) -> tuple[dict[str, Any], str]:
    field = f"artefacts[{key!r}]"
    artefact = _require_dict(input_value, field)
    _require_exact_keys(artefact, ARTEFACT_KEYS, field)
    number = _validate_pr_number(artefact["number"], f"{field}.number")
    if key != str(number):
        raise ManifestInvalidError(f"{field}: map key {key!r} does not match artefact PR number {number}")
    head_sha = _optional_sha(artefact["head_sha"], f"{field}.head_sha")
    batch_id_raw = artefact["batch_id"]
    batch_id = None if batch_id_raw is None else _validate_batch_id(batch_id_raw, f"{field}.batch_id")
    status = artefact["status"]
    if not isinstance(status, str) or status not in ARTEFACT_STATUSES:
        raise ManifestInvalidError(f"{field}.status is not a recognised artefact status: {status!r}")
    reason = _require_str(artefact["reason"], f"{field}.reason", max_length=MAX_REASON_LENGTH, allow_empty=True)
    return {"number": number, "head_sha": head_sha, "batch_id": batch_id, "status": status, "reason": reason}, str(number)


def _validate_batches(raw: object) -> dict[str, Any]:
    batches_raw = _require_dict(raw, "batches")
    if len(batches_raw) > MAX_BATCHES:
        raise ManifestInvalidError(f"manifest carries more than {MAX_BATCHES} batches")
    batches: dict[str, Any] = {}
    for batch_id_key, batch_value in batches_raw.items():
        if not isinstance(batch_id_key, str):
            raise ManifestInvalidError("batch map keys must be strings")
        _validate_batch_id(batch_id_key, f"batches key {batch_id_key!r}")
        batches[batch_id_key] = _validate_batch(batch_id_key, batch_value)
    return batches


def _validate_artefacts(raw: object) -> dict[str, Any]:
    artefacts_raw = _require_dict(raw, "artefacts")
    if len(artefacts_raw) > MAX_ARTEFACTS:
        raise ManifestInvalidError(f"manifest carries more than {MAX_ARTEFACTS} artefacts")
    artefacts: dict[str, Any] = {}
    for key, artefact_value in artefacts_raw.items():
        artefact, canonical_key = _validate_artefact(key, artefact_value)
        artefacts[canonical_key] = artefact
    return artefacts


def _check_source_entry(
    batch_id: str,
    status: str,
    source: Mapping[str, Any],
    seen_heads: dict[str, str],
    unresolved_owner: dict[int, str],
) -> None:
    head_sha = source["head_sha"]
    # A released source revision is free to be re-reserved (confirmed abort, or
    # the excluded PR of a partial landing). Unresolved and landed sources hold
    # their revision exclusively, and a landed revision can never be re-admitted.
    if source["state"] != SOURCE_RELEASED:
        if head_sha in seen_heads:
            raise ManifestInvalidError(f"source revision {head_sha} appears in both batch {seen_heads[head_sha]!r} and {batch_id!r}")
        seen_heads[head_sha] = batch_id
    if status in UNRESOLVED_BATCH_STATUSES:
        owner = unresolved_owner.get(source["number"])
        if owner is not None:
            raise ManifestInvalidError(f"PR #{source['number']} is reserved by two unresolved batches ({owner!r}, {batch_id!r})")
        unresolved_owner[source["number"]] = batch_id


def _check_source_invariants(
    batches: Mapping[str, Any],
    seen_heads: dict[str, str],
    unresolved_owner: dict[int, str],
) -> set[int]:
    source_numbers: set[int] = set()
    for batch_id, batch in batches.items():
        for source in batch["sources"]:
            _check_source_entry(batch_id, batch["status"], source, seen_heads, unresolved_owner)
            source_numbers.add(source["number"])
    return source_numbers


def _check_artefact_entry(
    key: str,
    artefact: Mapping[str, Any],
    batches: Mapping[str, Any],
    seen_heads: Mapping[str, str],
    source_numbers: set[int],
) -> None:
    batch_id = artefact["batch_id"]
    if batch_id is not None and batch_id not in batches:
        raise ManifestInvalidError(f"artefact PR #{artefact['number']} references unknown batch {batch_id!r}")
    if artefact["number"] in source_numbers:
        raise ManifestInvalidError(f"artefact PR #{artefact['number']} is also recorded as a batch source")
    if artefact["head_sha"] is not None and artefact["head_sha"] in seen_heads:
        raise ManifestInvalidError(f"artefact revision {artefact['head_sha']} is also recorded as a batch source")
    if key != str(artefact["number"]):
        raise ManifestInvalidError("artefact map key mismatch")


def _check_artefact_invariants(
    artefacts: Mapping[str, Any],
    batches: Mapping[str, Any],
    seen_heads: Mapping[str, str],
    source_numbers: set[int],
) -> None:
    for key, artefact in artefacts.items():
        _check_artefact_entry(key, artefact, batches, seen_heads, source_numbers)


def validate_manifest(manifest: object) -> dict[str, Any]:
    """Strictly validate a manifest; raise ``ManifestInvalidError`` on any defect."""
    data = _require_dict(manifest, "manifest")
    _require_exact_keys(data, MANIFEST_KEYS, "manifest")
    schema_version = data["schema_version"]
    if not _is_int(schema_version) or schema_version != SCHEMA_VERSION:
        raise ManifestInvalidError(f"manifest schema_version must be {SCHEMA_VERSION}, got {schema_version!r}")
    revision = data["revision"]
    if not _is_int(revision) or revision < 0:
        raise ManifestInvalidError("manifest revision must be a non-negative integer")
    batches = _validate_batches(data["batches"])
    artefacts = _validate_artefacts(data["artefacts"])

    # Cross-batch invariants: a revision may be held by only one batch at a
    # time (released revisions from an aborted or partially landed batch may be
    # re-reserved); an unresolved batch owns its source PR numbers exclusively;
    # artefact PRs are never source PRs; landed revisions are never re-reserved.
    seen_heads: dict[str, str] = {}
    unresolved_owner: dict[int, str] = {}
    source_numbers = _check_source_invariants(batches, seen_heads, unresolved_owner)
    _check_artefact_invariants(artefacts, batches, seen_heads, source_numbers)
    return data


# ---------------------------------------------------------------------------
# JSON I/O (bounded, strict, atomic)
# ---------------------------------------------------------------------------


def _reject_constant(value: str) -> Any:
    raise ManifestInvalidError(f"manifest contains a non-finite JSON constant {value!r}")


def _reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ManifestInvalidError(f"manifest contains duplicate JSON key {key!r}")
        result[key] = value
    return result


def parse_manifest_text(text: str, *, source: str = "manifest") -> dict[str, Any]:
    """Parse and validate manifest JSON text, rejecting duplicate keys and NaN."""
    try:
        data = json.loads(text, object_pairs_hook=_reject_duplicate_keys, parse_constant=_reject_constant)
    except ManifestInvalidError:
        raise
    except json.JSONDecodeError as exc:
        raise ManifestInvalidError(f"{source} is not valid JSON: {exc}") from exc
    return validate_manifest(data)


def serialize_manifest(manifest: Mapping[str, Any]) -> bytes:
    """Validate and deterministically serialise a manifest to UTF-8 bytes."""
    validated = validate_manifest(dict(manifest))
    text = json.dumps(validated, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return (text + "\n").encode("utf-8")


def initial_manifest() -> dict[str, Any]:
    """Return a fresh empty manifest."""
    return {"schema_version": SCHEMA_VERSION, "revision": 0, "batches": {}, "artefacts": {}}


def _read_bounded_bytes(path: Path, *, max_bytes: int, label: str) -> bytes:
    try:
        with path.open("rb") as handle:
            raw = handle.read(max_bytes + 1)
    except FileNotFoundError as exc:
        raise BatchStateError(f"{label} not found: {path}") from exc
    except OSError as exc:
        raise BatchStateError(f"could not read {label} {path}: {exc}") from exc
    if len(raw) > max_bytes:
        raise BatchStateError(f"{label} exceeds the maximum size {max_bytes} bytes")
    return raw


def load_manifest(path: str | Path, *, missing_ok: bool = False) -> dict[str, Any]:
    """Load and strictly validate a manifest from ``path``."""
    file_path = Path(path)
    if missing_ok and not file_path.exists():
        return initial_manifest()
    raw = _read_bounded_bytes(file_path, max_bytes=MAX_MANIFEST_BYTES, label="batch manifest")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ManifestInvalidError(f"batch manifest {file_path} is not UTF-8: {exc}") from exc
    return parse_manifest_text(text, source=str(file_path))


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
    if sys.platform.startswith("linux"):
        # fsync the directory so the rename is durable on POSIX filesystems that
        # support it. Non-Linux platforms are covered by the atomic rename.
        dir_fd = os.open(str(parent), os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)


def save_manifest(path: str | Path, manifest: Mapping[str, Any]) -> None:
    """Validate and atomically persist a manifest."""
    data = serialize_manifest(manifest)
    _atomic_write_bytes(Path(path), data)


def parse_bounded_json(path: str | Path, *, label: str, max_bytes: int = MAX_INPUT_BYTES) -> Any:
    """Read bounded, duplicate-key-free JSON from a file (untrusted input)."""
    raw = _read_bounded_bytes(Path(path), max_bytes=max_bytes, label=label)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise BatchStateError(f"{label} {path} is not UTF-8: {exc}") from exc
    try:
        return json.loads(text, object_pairs_hook=_reject_duplicate_keys, parse_constant=_reject_constant)
    except ManifestInvalidError:
        raise
    except json.JSONDecodeError as exc:
        raise BatchStateError(f"{label} {path} is not valid JSON: {exc}") from exc


# ---------------------------------------------------------------------------
# Single-writer file lock and manifest store
# ---------------------------------------------------------------------------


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


class ManifestStore:
    """A durable file-backed manifest store with single-writer locking."""

    def __init__(self, path: str | Path, *, lock_path: str | Path | None = None) -> None:
        self.path = Path(path)
        self.lock_path = _lock_path_for(self.path) if lock_path is None else Path(lock_path)

    def read(self, *, missing_ok: bool = False) -> dict[str, Any]:
        with FileLock(self.lock_path):
            return load_manifest(self.path, missing_ok=missing_ok)

    def update(
        self,
        operation: Callable[[dict[str, Any]], dict[str, Any]],
        *,
        missing_ok: bool = False,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Run one transition under the lock; write only when it changed state."""
        with FileLock(self.lock_path):
            state = load_manifest(self.path, missing_ok=missing_ok)
            result = operation(state)
            if result.get("changed"):
                save_manifest(self.path, state)
            return state, result


# ---------------------------------------------------------------------------
# Transitions (idempotent, crash-safe)
# ---------------------------------------------------------------------------


def _apply_transition(state: dict[str, Any], operation: Callable[[dict[str, Any]], dict[str, Any]]) -> dict[str, Any]:
    """Apply one transition atomically in memory; leave ``state`` untouched on error."""
    validate_manifest(state)
    working = copy.deepcopy(state)
    result = operation(working)
    changed = bool(result.get("changed"))
    if changed:
        working["revision"] = int(working["revision"]) + 1
    validate_manifest(working)
    if changed:
        state.clear()
        state.update(working)
    return result


def _get_batch(working: dict[str, Any], batch_id: str) -> dict[str, Any]:
    _validate_batch_id(batch_id)
    batch = working["batches"].get(batch_id)
    if batch is None:
        raise BatchStateError(f"unknown batch {batch_id!r}")
    return cast("dict[str, Any]", batch)


def _normalise_reserve_source(value: object, index: int) -> tuple[int, str]:
    source = _require_dict(value, f"sources[{index}]")
    extra = set(source.keys()) - {"number", "head_sha"}
    if extra:
        raise ManifestInvalidError(f"sources[{index}] has unknown keys {sorted(extra)}")
    number = _validate_pr_number(source.get("number"), f"sources[{index}].number")
    head_sha = _require_sha(source.get("head_sha"), f"sources[{index}].head_sha")
    return number, head_sha


def _existing_batch_result(
    working: dict[str, Any],
    batch_id: str,
    base_sha: str,
    sources: list[dict[str, Any]],
) -> dict[str, Any] | None:
    existing = working["batches"].get(batch_id)
    if existing is None:
        return None
    same_base = existing["base_sha"] == base_sha
    existing_sources = [(source["number"], source["head_sha"]) for source in existing["sources"]]
    same_sources = existing_sources == [(source["number"], source["head_sha"]) for source in sources]
    if same_base and same_sources:
        return {"changed": False, "batch_id": batch_id, "reserved_count": len(sources), "status": existing["status"]}
    raise BatchStateError(f"batch {batch_id!r} already exists with a different composition; refusing a second reservation")


def _index_landed_revisions(batches: Mapping[str, Any]) -> dict[str, str]:
    landed_revisions: dict[str, str] = {}
    for other_id, other in batches.items():
        for source in other["sources"]:
            if source["state"] == SOURCE_LANDED:
                landed_revisions[source["head_sha"]] = other_id
    return landed_revisions


def _index_unresolved_sources(batches: Mapping[str, Any]) -> tuple[dict[int, str], dict[str, str]]:
    unresolved_numbers: dict[int, str] = {}
    unresolved_revisions: dict[str, str] = {}
    for other_id, other in batches.items():
        if other["status"] in UNRESOLVED_BATCH_STATUSES:
            for source in other["sources"]:
                unresolved_numbers[source["number"]] = other_id
                unresolved_revisions[source["head_sha"]] = other_id
    return unresolved_numbers, unresolved_revisions


def _artefact_reservation_sets(artefacts: Mapping[str, Any]) -> tuple[set[int], set[str]]:
    artefact_numbers = {int(number) for number in artefacts}
    artefact_heads = {entry["head_sha"] for entry in artefacts.values() if entry["head_sha"] is not None}
    return artefact_numbers, artefact_heads


def _reject_reservation_conflict(
    source: Mapping[str, Any],
    *,
    landed_revisions: Mapping[str, str],
    unresolved_numbers: Mapping[int, str],
    unresolved_revisions: Mapping[str, str],
    artefact_numbers: set[int],
    artefact_heads: set[str],
) -> None:
    number = source["number"]
    head_sha = source["head_sha"]
    if head_sha in landed_revisions:
        raise BatchStateError(f"source revision {head_sha} already landed in batch {landed_revisions[head_sha]!r}; a landed revision is never re-admitted")
    if number in unresolved_numbers:
        raise BatchStateError(f"PR #{number} is already reserved by batch {unresolved_numbers[number]!r}; refusing double admission")
    if head_sha in unresolved_revisions:
        raise BatchStateError(f"revision {head_sha} is already reserved by batch {unresolved_revisions[head_sha]!r}; refusing double admission")
    if number in artefact_numbers or head_sha in artefact_heads:
        raise BatchStateError(f"PR #{number} / revision {head_sha} is a batch artefact and cannot be reserved as a source")


def _reserve_impl(working: dict[str, Any], batch_id: str, base_sha: str, sources: list[dict[str, Any]]) -> dict[str, Any]:
    _validate_batch_id(batch_id)
    base_sha = _require_sha(base_sha, "base_sha")
    existing_result = _existing_batch_result(working, batch_id, base_sha, sources)
    if existing_result is not None:
        return existing_result

    landed_revisions = _index_landed_revisions(working["batches"])
    unresolved_numbers, unresolved_revisions = _index_unresolved_sources(working["batches"])
    artefact_numbers, artefact_heads = _artefact_reservation_sets(working["artefacts"])
    for source in sources:
        _reject_reservation_conflict(
            source,
            landed_revisions=landed_revisions,
            unresolved_numbers=unresolved_numbers,
            unresolved_revisions=unresolved_revisions,
            artefact_numbers=artefact_numbers,
            artefact_heads=artefact_heads,
        )

    batch = {
        "batch_id": batch_id,
        "status": BATCH_ACTIVE,
        "base_sha": base_sha,
        "sources": sources,
        "batch_head": None,
        "validation_attempts": [],
        "repair_commit": None,
        "approval": None,
        "landing_commit": None,
        "reason": "",
    }
    working["batches"][batch_id] = batch
    return {"changed": True, "batch_id": batch_id, "reserved_count": len(sources), "status": BATCH_ACTIVE}


def reserve_sources(
    state: dict[str, Any],
    batch_id: str,
    *,
    base_sha: str,
    sources: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Atomically reserve 1..8 source PR revisions for ``batch_id``."""
    if not isinstance(sources, Sequence) or isinstance(sources, (str, bytes)) or not 1 <= len(sources) <= MAX_SOURCES:
        raise ManifestInvalidError(f"reserve_sources requires between 1 and {MAX_SOURCES} sources")
    normalised_pairs = [_normalise_reserve_source(item, index) for index, item in enumerate(sources)]
    numbers = [number for number, _ in normalised_pairs]
    if len(set(numbers)) != len(numbers):
        raise ManifestInvalidError("reserve_sources received duplicate PR numbers")
    head_shas = [head_sha for _, head_sha in normalised_pairs]
    if len(set(head_shas)) != len(head_shas):
        raise ManifestInvalidError("reserve_sources received duplicate source revisions")
    normalised = [{"number": number, "head_sha": head_sha, "squash_commit": None, "state": SOURCE_RESERVED} for number, head_sha in normalised_pairs]
    return _apply_transition(state, lambda working: _reserve_impl(working, batch_id, base_sha, normalised))


def _record_squash_commits_impl(working: dict[str, Any], batch_id: str, commits: Mapping[int, str]) -> dict[str, Any]:
    batch = _get_batch(working, batch_id)
    if batch["status"] != BATCH_ACTIVE:
        raise BatchStateError(f"cannot record squash commits for batch {batch_id!r} in status {batch['status']!r}")
    if not commits:
        return {"changed": False, "batch_id": batch_id, "recorded": 0}
    by_number = {source["number"]: source for source in batch["sources"]}
    validated: dict[int, str] = {}
    for raw_number, raw_sha in commits.items():
        if not _is_int(raw_number):
            raise ManifestInvalidError("squash commit map keys must be integer PR numbers")
        number = int(raw_number)
        sha = _require_sha(raw_sha, f"squash_commits[{number}]")
        if number not in by_number:
            raise BatchStateError(f"PR #{number} is not a source of batch {batch_id!r}")
        existing = by_number[number]["squash_commit"]
        if existing is not None and existing != sha:
            raise BatchStateError(f"PR #{number} already has a recorded squash commit {existing}; refusing to rewrite it")
        validated[number] = sha
    changed = False
    for number, sha in validated.items():
        if by_number[number]["squash_commit"] is None:
            by_number[number]["squash_commit"] = sha
            changed = True
    return {"changed": changed, "batch_id": batch_id, "recorded": len(validated)}


def record_squash_commits(state: dict[str, Any], batch_id: str, commits: Mapping[int, str]) -> dict[str, Any]:
    """Record each source PR's squash commit on the batch branch (idempotent)."""
    return _apply_transition(state, lambda working: _record_squash_commits_impl(working, batch_id, commits))


def _recorded_attempt_matches(
    batch: Mapping[str, Any],
    attempt_key: str,
    outcome: str,
    head_sha: str,
) -> bool:
    """Return True when the identical attempt is already recorded; reject a clash."""
    for attempt in batch["validation_attempts"]:
        if attempt["attempt_key"] != attempt_key:
            continue
        if attempt["outcome"] == outcome and attempt["head_sha"] == head_sha:
            return True
        raise BatchStateError(f"validation attempt {attempt_key!r} is already recorded with different content")
    return False


def _mark_reserved_sources_validating(batch: dict[str, Any]) -> None:
    for source in batch["sources"]:
        if source["state"] == SOURCE_RESERVED:
            source["state"] = SOURCE_VALIDATING


def _record_validation_attempt_impl(
    working: dict[str, Any],
    batch_id: str,
    attempt_key: str,
    *,
    outcome: str,
    head_sha: str,
) -> dict[str, Any]:
    batch = _get_batch(working, batch_id)
    if batch["status"] != BATCH_ACTIVE:
        raise BatchStateError(f"cannot record a validation attempt for batch {batch_id!r} in status {batch['status']!r}; reconcile or confirm an abort first")
    attempt_key = _require_str(attempt_key, "attempt_key", max_length=MAX_ATTEMPT_KEY_LENGTH)
    if not isinstance(outcome, str) or outcome not in ATTEMPT_OUTCOMES:
        raise ManifestInvalidError(f"validation outcome must be one of {sorted(ATTEMPT_OUTCOMES)}, got {outcome!r}")
    head_sha = _require_sha(head_sha, "head_sha")
    if _recorded_attempt_matches(batch, attempt_key, outcome, head_sha):
        return {"changed": False, "batch_id": batch_id, "attempt_key": attempt_key, "outcome": outcome}
    if len(batch["validation_attempts"]) >= MAX_VALIDATION_ATTEMPTS:
        raise BatchStateError(f"batch {batch_id!r} already has the maximum {MAX_VALIDATION_ATTEMPTS} validation attempts")
    batch_head = batch["batch_head"]
    if batch_head is None:
        batch["batch_head"] = head_sha
    elif batch_head != head_sha:
        raise BatchStateError(f"validation attempt head {head_sha} differs from the recorded batch head {batch_head}")
    batch["validation_attempts"].append({"attempt_key": attempt_key, "head_sha": head_sha, "outcome": outcome})
    if outcome == ATTEMPT_STARTED:
        _mark_reserved_sources_validating(batch)
    return {"changed": True, "batch_id": batch_id, "attempt_key": attempt_key, "outcome": outcome}


def record_validation_attempt(
    state: dict[str, Any],
    batch_id: str,
    attempt_key: str,
    *,
    outcome: str,
    head_sha: str,
) -> dict[str, Any]:
    """Append one idempotent validation attempt (started/passed/failed/parked/uncertain)."""
    return _apply_transition(state, lambda working: _record_validation_attempt_impl(working, batch_id, attempt_key, outcome=outcome, head_sha=head_sha))


def _record_repair_impl(working: dict[str, Any], batch_id: str, repair_commit: str, batch_head: str) -> dict[str, Any]:
    batch = _get_batch(working, batch_id)
    if batch["status"] != BATCH_ACTIVE:
        raise BatchStateError(f"cannot record a repair for batch {batch_id!r} in status {batch['status']!r}")
    repair_commit = _require_sha(repair_commit, "repair_commit")
    batch_head = _require_sha(batch_head, "batch_head")
    if batch["repair_commit"] is not None:
        if batch["repair_commit"] == repair_commit and batch["batch_head"] == batch_head:
            return {"changed": False, "batch_id": batch_id, "repair_commit": repair_commit}
        raise BatchStateError(f"batch {batch_id!r} already recorded one repair cycle; refusing a second repair for the same composition")
    current_head = batch["batch_head"]
    if current_head is None:
        raise BatchStateError(f"batch {batch_id!r} has no recorded batch head before repair")
    if batch_head == current_head:
        raise BatchStateError("a repair must bind a new batch head; refusing an unchanged repair head")
    batch["repair_commit"] = repair_commit
    batch["batch_head"] = batch_head
    # An approval bound the pre-repair head only; a repaired head needs fresh approval.
    batch["approval"] = None
    batch["reason"] = ""
    for source in batch["sources"]:
        if source["state"] in {SOURCE_RESERVED, SOURCE_VALIDATING, SOURCE_REPAIRED}:
            source["state"] = SOURCE_REPAIRED
    return {"changed": True, "batch_id": batch_id, "repair_commit": repair_commit, "batch_head": batch_head}


def record_repair(state: dict[str, Any], batch_id: str, *, repair_commit: str, batch_head: str) -> dict[str, Any]:
    """Record the single repair commit and new batch head (idempotent)."""
    return _apply_transition(state, lambda working: _record_repair_impl(working, batch_id, repair_commit, batch_head))


def _record_approval_impl(working: dict[str, Any], batch_id: str, batch_head: str, approver: str) -> dict[str, Any]:
    batch = _get_batch(working, batch_id)
    if batch["status"] != BATCH_ACTIVE:
        raise BatchStateError(f"cannot record an approval for batch {batch_id!r} in status {batch['status']!r}")
    batch_head = _require_sha(batch_head, "batch_head")
    approver = _require_str(approver, "approver", max_length=MAX_APPROVER_LENGTH)
    if batch["batch_head"] is None:
        raise BatchStateError(f"batch {batch_id!r} has no recorded batch head; approval must bind the exact combined batch head")
    if batch["batch_head"] != batch_head:
        raise BatchStateError(f"approval batch_head {batch_head} does not match the recorded combined batch head {batch['batch_head']}")
    existing = batch["approval"]
    if existing is not None:
        if existing["batch_head"] == batch_head and existing["approver"] == approver:
            return {"changed": False, "batch_id": batch_id, "approval": existing}
        raise BatchStateError(f"batch {batch_id!r} already carries a different approval; refusing to overwrite it")
    batch["approval"] = {"batch_head": batch_head, "approver": approver}
    return {"changed": True, "batch_id": batch_id, "approval": batch["approval"]}


def record_approval(state: dict[str, Any], batch_id: str, *, batch_head: str, approver: str) -> dict[str, Any]:
    """Record an approval binding the exact combined batch head (idempotent)."""
    return _apply_transition(state, lambda working: _record_approval_impl(working, batch_id, batch_head, approver))


def _bind_landing_approval(batch: dict[str, Any], batch_id: str, batch_head: str, approver: str | None) -> None:
    approval = batch["approval"]
    if approval is None:
        if approver is None or not approver.strip():
            raise BatchStateError(f"cannot land batch {batch_id!r}: an approval binding the combined batch head is required")
        approver = _require_str(approver, "approver", max_length=MAX_APPROVER_LENGTH)
        batch["approval"] = {"batch_head": batch_head, "approver": approver}
    elif approval["batch_head"] != batch_head:
        raise BatchStateError(f"cannot land batch {batch_id!r}: recorded approval binds {approval['batch_head']}, not the batch head {batch_head}")


def _record_landing_impl(working: dict[str, Any], batch_id: str, landing_commit: str, approver: str | None) -> dict[str, Any]:
    batch = _get_batch(working, batch_id)
    landing_commit = _require_sha(landing_commit, "landing_commit")
    if batch["status"] == BATCH_LANDED:
        if batch["landing_commit"] == landing_commit:
            return {"changed": False, "batch_id": batch_id, "landing_commit": landing_commit, "status": BATCH_LANDED}
        raise BatchStateError(f"batch {batch_id!r} already landed at {batch['landing_commit']}; refusing a second landing commit")
    if batch["status"] == BATCH_PARTIALLY_LANDED:
        raise BatchStateError(f"batch {batch_id!r} already partially landed at {batch['landing_commit']}; refusing a full landing")
    if batch["status"] == BATCH_ABORTED:
        raise BatchStateError(f"cannot land batch {batch_id!r}: it is aborted and its reservations were released")
    if batch["status"] == BATCH_PARKED:
        raise BatchStateError(f"cannot land batch {batch_id!r}: it is parked (confirm an abort to release it)")
    batch_head = batch["batch_head"]
    if batch_head is None:
        raise BatchStateError(f"cannot land batch {batch_id!r}: no combined batch head was recorded")
    _bind_landing_approval(batch, batch_id, batch_head, approver)
    batch["status"] = BATCH_LANDED
    batch["landing_commit"] = landing_commit
    batch["reason"] = ""
    for source in batch["sources"]:
        source["state"] = SOURCE_LANDED
    return {"changed": True, "batch_id": batch_id, "landing_commit": landing_commit, "status": BATCH_LANDED}


def record_landing(
    state: dict[str, Any],
    batch_id: str,
    *,
    landing_commit: str,
    approver: str | None = None,
) -> dict[str, Any]:
    """Record the final landing commit, mark every source landed, never land twice."""
    return _apply_transition(state, lambda working: _record_landing_impl(working, batch_id, landing_commit, approver))


def _partial_landed_numbers(batch: Mapping[str, Any]) -> set[int]:
    return {int(source["number"]) for source in batch["sources"] if source["state"] == SOURCE_LANDED}


def _record_partial_landing_impl(
    working: dict[str, Any],
    batch_id: str,
    landing_commit: str,
    merged_prs: set[int],
    approver: str | None,
) -> dict[str, Any]:
    batch = _get_batch(working, batch_id)
    landing_commit = _require_sha(landing_commit, "landing_commit")
    batch_numbers = {int(source["number"]) for source in batch["sources"]}
    unknown = sorted(merged_prs - batch_numbers)
    if unknown:
        raise BatchStateError(f"merged PR(s) {unknown} are not sources of batch {batch_id!r}")
    if not merged_prs:
        raise BatchStateError("a partial landing requires at least one merged source PR")
    missing = batch_numbers - merged_prs
    if not missing:
        return _record_landing_impl(working, batch_id, landing_commit, approver)
    if batch["status"] == BATCH_PARTIALLY_LANDED:
        if batch["landing_commit"] == landing_commit and _partial_landed_numbers(batch) == merged_prs:
            return {
                "changed": False,
                "batch_id": batch_id,
                "landing_commit": landing_commit,
                "status": BATCH_PARTIALLY_LANDED,
                "landed_prs": sorted(merged_prs),
                "released_prs": sorted(missing),
            }
        raise BatchStateError(f"batch {batch_id!r} already partially landed with a different outcome; refusing a rewrite")
    if batch["status"] == BATCH_LANDED:
        raise BatchStateError(f"batch {batch_id!r} already landed at {batch['landing_commit']}; refusing a partial landing")
    if batch["status"] == BATCH_ABORTED:
        raise BatchStateError(f"cannot partially land batch {batch_id!r}: it is aborted and its reservations were released")
    if batch["status"] == BATCH_PARKED:
        raise BatchStateError(f"cannot land batch {batch_id!r}: it is parked (confirm an abort to release it)")
    batch_head = batch["batch_head"]
    if batch_head is None:
        raise BatchStateError(f"cannot land batch {batch_id!r}: no combined batch head was recorded")
    _bind_landing_approval(batch, batch_id, batch_head, approver)
    batch["status"] = BATCH_PARTIALLY_LANDED
    batch["landing_commit"] = landing_commit
    batch["reason"] = f"partial landing: merged PR(s) {sorted(merged_prs)}; released PR(s) {sorted(missing)}"[:MAX_REASON_LENGTH]
    for source in batch["sources"]:
        source["state"] = SOURCE_LANDED if int(source["number"]) in merged_prs else SOURCE_RELEASED
    return {
        "changed": True,
        "batch_id": batch_id,
        "landing_commit": landing_commit,
        "status": BATCH_PARTIALLY_LANDED,
        "landed_prs": sorted(merged_prs),
        "released_prs": sorted(missing),
    }


def record_partial_landing(
    state: dict[str, Any],
    batch_id: str,
    *,
    landing_commit: str,
    merged_prs: Iterable[int],
    approver: str | None = None,
) -> dict[str, Any]:
    """Record a partial landing: merged sources stay landed, unmerged sources release."""
    merged = {_validate_pr_number(number, "merged_prs") for number in merged_prs}
    return _apply_transition(state, lambda working: _record_partial_landing_impl(working, batch_id, landing_commit, merged, approver))


def _mark_parked_impl(working: dict[str, Any], batch_id: str, reason: str) -> dict[str, Any]:
    batch = _get_batch(working, batch_id)
    reason = _require_str(reason, "reason", max_length=MAX_REASON_LENGTH)
    if batch["status"] == BATCH_PARKED:
        return {"changed": False, "batch_id": batch_id, "status": BATCH_PARKED, "reason": batch["reason"]}
    if batch["status"] in TERMINAL_BATCH_STATUSES:
        raise BatchStateError(f"cannot park batch {batch_id!r} in terminal status {batch['status']!r}")
    batch["status"] = BATCH_PARKED
    batch["reason"] = reason
    for source in batch["sources"]:
        source["state"] = SOURCE_PARKED
    return {"changed": True, "batch_id": batch_id, "status": BATCH_PARKED, "reason": reason}


def mark_parked(state: dict[str, Any], batch_id: str, *, reason: str) -> dict[str, Any]:
    """Park a batch, holding its reservations until a confirmed abort."""
    return _apply_transition(state, lambda working: _mark_parked_impl(working, batch_id, reason))


def _abort_batch_impl(working: dict[str, Any], batch_id: str, confirmed: bool, reason: str) -> dict[str, Any]:
    if confirmed is not True:
        raise BatchStateError("releasing reserved sources requires a confirmed abort (confirmed=True)")
    reason = _require_str(reason, "reason", max_length=MAX_REASON_LENGTH)
    batch = _get_batch(working, batch_id)
    if batch["status"] == BATCH_ABORTED:
        return {"changed": False, "batch_id": batch_id, "status": BATCH_ABORTED, "released": len(batch["sources"])}
    if batch["status"] in {BATCH_LANDED, BATCH_PARTIALLY_LANDED}:
        raise BatchStateError(f"cannot abort batch {batch_id!r}: it already landed")
    batch["status"] = BATCH_ABORTED
    batch["reason"] = reason
    batch["landing_commit"] = None
    for source in batch["sources"]:
        source["state"] = SOURCE_RELEASED
    for artefact in working["artefacts"].values():
        if artefact["batch_id"] == batch_id and artefact["status"] == ARTEFACT_ACTIVE:
            artefact["status"] = ARTEFACT_ABANDONED
            if not artefact["reason"]:
                artefact["reason"] = f"batch {batch_id} aborted: {reason}"[:MAX_REASON_LENGTH]
    return {"changed": True, "batch_id": batch_id, "status": BATCH_ABORTED, "released": len(batch["sources"])}


def abort_batch(state: dict[str, Any], batch_id: str, *, confirmed: bool, reason: str) -> dict[str, Any]:
    """Confirmed abort: the ONLY path that releases reserved sources."""
    return _apply_transition(state, lambda working: _abort_batch_impl(working, batch_id, confirmed, reason))


def _register_artefact_impl(working: dict[str, Any], number: int, head_sha: str | None, batch_id: str | None) -> dict[str, Any]:
    number = _validate_pr_number(number, "number")
    head_sha = _optional_sha(head_sha, "head_sha")
    if batch_id is not None:
        batch_id = _validate_batch_id(batch_id)
        if batch_id not in working["batches"]:
            raise BatchStateError(f"artefact references unknown batch {batch_id!r}")
    key = str(number)
    existing = working["artefacts"].get(key)
    if existing is not None:
        if existing["head_sha"] == head_sha and existing["batch_id"] == batch_id:
            return {"changed": False, "number": number, "status": existing["status"]}
        raise BatchStateError(f"artefact PR #{number} is already registered with different details")
    for batch in working["batches"].values():
        for source in batch["sources"]:
            if source["number"] == number or (head_sha is not None and source["head_sha"] == head_sha):
                raise BatchStateError(f"PR #{number} is already recorded as a batch source; it cannot be registered as an artefact")
    working["artefacts"][key] = {"number": number, "head_sha": head_sha, "batch_id": batch_id, "status": ARTEFACT_ACTIVE, "reason": ""}
    return {"changed": True, "number": number, "status": ARTEFACT_ACTIVE}


def register_artefact(state: dict[str, Any], number: int, *, head_sha: str | None = None, batch_id: str | None = None) -> dict[str, Any]:
    """Record a batch-artefact PR so admission never treats it as a source."""
    return _apply_transition(state, lambda working: _register_artefact_impl(working, number, head_sha, batch_id))


def _abandon_artefact_impl(working: dict[str, Any], number: int, reason: str) -> dict[str, Any]:
    number = _validate_pr_number(number, "number")
    reason = _require_str(reason, "reason", max_length=MAX_REASON_LENGTH)
    key = str(number)
    artefact = working["artefacts"].get(key)
    if artefact is None:
        raise BatchStateError(f"unknown batch artefact PR #{number}")
    if artefact["status"] == ARTEFACT_ABANDONED:
        return {"changed": False, "number": number, "status": ARTEFACT_ABANDONED}
    artefact["status"] = ARTEFACT_ABANDONED
    artefact["reason"] = reason
    return {"changed": True, "number": number, "status": ARTEFACT_ABANDONED}


def abandon_artefact(state: dict[str, Any], number: int, *, reason: str) -> dict[str, Any]:
    """Mark a batch-artefact PR abandoned (it stays excluded from admission)."""
    return _apply_transition(state, lambda working: _abandon_artefact_impl(working, number, reason))


# ---------------------------------------------------------------------------
# Crash recovery / reconciliation
# ---------------------------------------------------------------------------


def _batch_candidate_commits(batch: Mapping[str, Any]) -> list[str]:
    candidates: list[str] = []
    for value in (batch.get("landing_commit"), batch.get("batch_head"), batch.get("repair_commit")):
        if isinstance(value, str) and value and value not in candidates:
            candidates.append(value)
    for source in batch.get("sources", []):
        for field in ("head_sha", "squash_commit"):
            value = source.get(field)
            if isinstance(value, str) and value and value not in candidates:
                candidates.append(value)
    return candidates


def _source_candidate_commits(source: Mapping[str, Any]) -> list[str]:
    candidates: list[str] = []
    for field in ("head_sha", "squash_commit"):
        value = source.get(field)
        if isinstance(value, str) and value and value not in candidates:
            candidates.append(value)
    return candidates


def _observed_batch_landing(
    batch: Mapping[str, Any],
    landed_commits: Mapping[str, str],
) -> str | None:
    for value in (batch.get("landing_commit"), batch.get("batch_head"), batch.get("repair_commit")):
        if isinstance(value, str) and value and value in landed_commits:
            return landed_commits[value]
    return None


def _observed_source_landings(batch: Mapping[str, Any], landed_commits: Mapping[str, str]) -> dict[int, str]:
    observed: dict[int, str] = {}
    for source in batch.get("sources", []):
        for candidate in _source_candidate_commits(source):
            if candidate in landed_commits:
                observed[int(source["number"])] = landed_commits[candidate]
                break
    return observed


def _mark_batch_landed(batch: dict[str, Any], landing_commit: str) -> None:
    _require_sha(landing_commit, "landed_commits value")
    batch["status"] = BATCH_LANDED
    batch["landing_commit"] = landing_commit
    batch["reason"] = ""
    for source in batch["sources"]:
        source["state"] = SOURCE_LANDED


def _mark_batch_partially_landed(batch: dict[str, Any], landing_commit: str, landed_numbers: set[int]) -> None:
    _require_sha(landing_commit, "landed_commits value")
    missing = sorted(int(source["number"]) for source in batch["sources"] if int(source["number"]) not in landed_numbers)
    batch["status"] = BATCH_PARTIALLY_LANDED
    batch["landing_commit"] = landing_commit
    batch["reason"] = f"reconcile: observed partial landing of PR(s) {sorted(landed_numbers)}; released PR(s) {missing}"[:MAX_REASON_LENGTH]
    for source in batch["sources"]:
        source["state"] = SOURCE_LANDED if int(source["number"]) in landed_numbers else SOURCE_RELEASED


def _classify_batch_for_reconcile(
    batch_id: str,
    batch: dict[str, Any],
    landed_commits: Mapping[str, str],
    live_batch_ids: frozenset[str],
) -> tuple[str, bool]:
    status = batch["status"]
    if status in {BATCH_LANDED, BATCH_PARTIALLY_LANDED}:
        return "landed", False
    if status == BATCH_ABORTED:
        return "aborted", False
    observed_landing = _observed_batch_landing(batch, landed_commits)
    observed_sources = _observed_source_landings(batch, landed_commits)
    if status == BATCH_PARKED and (observed_landing is not None or observed_sources):
        raise BatchStateError(f"batch {batch_id!r} is parked but a candidate commit is observed landed; conflicting state")
    if observed_landing is not None:
        _mark_batch_landed(batch, observed_landing)
        return "landed", True
    if observed_sources:
        landing_commit = [observed_sources[source["number"]] for source in batch["sources"] if source["number"] in observed_sources][-1]
        landed_numbers = set(observed_sources)
        if landed_numbers == {int(source["number"]) for source in batch["sources"]}:
            _mark_batch_landed(batch, landing_commit)
            return "landed", True
        _mark_batch_partially_landed(batch, landing_commit, landed_numbers)
        return "landed", True
    if status == BATCH_PARKED:
        return "parked", False
    if status == BATCH_ACTIVE and batch_id not in live_batch_ids:
        batch["status"] = BATCH_UNCERTAIN
        batch["reason"] = "reconcile: no live run and no observed landing; reservations held until confirmed abort"
        return "uncertain", True
    if status == BATCH_UNCERTAIN:
        return "uncertain", False
    return "active", False


def _reconcile_impl(
    working: dict[str, Any],
    landed_commits: Mapping[str, str],
    live_batch_ids: frozenset[str],
) -> dict[str, Any]:
    changed_any = False
    landed: list[str] = []
    uncertain: list[str] = []
    active: list[str] = []
    parked: list[str] = []
    aborted: list[str] = []
    buckets = {"landed": landed, "uncertain": uncertain, "active": active, "parked": parked, "aborted": aborted}
    for batch_id in sorted(working["batches"]):
        bucket, changed = _classify_batch_for_reconcile(batch_id, working["batches"][batch_id], landed_commits, live_batch_ids)
        buckets[bucket].append(batch_id)
        changed_any = changed_any or changed
    return {
        "changed": changed_any,
        "landed": landed,
        "uncertain": uncertain,
        "active": active,
        "parked": parked,
        "aborted": aborted,
    }


def reconcile_state(
    state: dict[str, Any],
    *,
    landed_commits: Mapping[str, str],
    live_batch_ids: Iterable[str] = (),
) -> dict[str, Any]:
    """Reconcile active/uncertain/landed batches on restart.

    ``landed_commits`` maps a recorded commit (batch head, landing commit,
    repair or source/squash commit) to the landing commit observed on main.
    Any active batch not in ``live_batch_ids`` without landing evidence becomes
    ``uncertain`` and keeps its reservations: unknown state fails closed and is
    never silently released.
    """
    if not isinstance(landed_commits, Mapping):
        raise ManifestInvalidError("landed_commits must be a mapping")
    normalised_landed: dict[str, str] = {}
    for candidate, landing in landed_commits.items():
        candidate_sha = _require_sha(candidate, "landed_commits key")
        landing_sha = _require_sha(landing, f"landed_commits[{candidate_sha}]")
        normalised_landed[candidate_sha] = landing_sha
    live = frozenset(_validate_batch_id(item, "live_batch_id") for item in live_batch_ids)
    return _apply_transition(state, lambda working: _reconcile_impl(working, normalised_landed, live))


# ---------------------------------------------------------------------------
# Exclusion predicates (used by eligibility and admission)
# ---------------------------------------------------------------------------


def is_batch_artefact(head_ref: object = None, labels: Iterable[str] | None = None) -> bool:
    """True when a PR's branch namespace or labels mark it as a batch artefact."""
    if isinstance(head_ref, str) and head_ref.startswith(BATCH_BRANCH_PREFIX):
        return True
    if labels is not None:
        return any(str(label) == BATCH_ARTEFACT_LABEL for label in labels)
    return False


def landed_revision_reason(manifest: Mapping[str, Any], *, number: int | None = None, head_sha: str | None = None) -> str | None:
    """Return why this PR revision already landed, or None for new work.

    A landed revision is never re-admitted. A newer head SHA on the same source
    PR is NOT a landed revision: it is new work that still has to pass fresh
    eligibility and review in admission.
    """
    validate_manifest(dict(manifest))
    if head_sha is not None:
        _require_sha(head_sha, "head_sha")
    landed_batches = manifest["batches"]
    for batch_id, batch in landed_batches.items():
        for source in batch["sources"]:
            if source["state"] != SOURCE_LANDED:
                continue
            if head_sha is not None and source["head_sha"] == head_sha:
                return f"revision {head_sha} already landed in batch {batch_id!r}"
            if head_sha is None and number is not None and source["number"] == number:
                return f"PR #{number} already landed in batch {batch_id!r} (no head SHA supplied; fail closed)"
    return None


def reserved_source_reason(manifest: Mapping[str, Any], *, number: int | None = None, head_sha: str | None = None) -> str | None:
    """Return why this PR/revision is reserved by an unresolved batch, or None."""
    validate_manifest(dict(manifest))
    if head_sha is not None:
        _require_sha(head_sha, "head_sha")
    for batch_id, batch in manifest["batches"].items():
        if batch["status"] not in UNRESOLVED_BATCH_STATUSES:
            continue
        for source in batch["sources"]:
            if number is not None and source["number"] == number:
                return f"PR #{number} is reserved by batch {batch_id!r} ({batch['status']})"
            if head_sha is not None and source["head_sha"] == head_sha:
                return f"revision {head_sha} is reserved by batch {batch_id!r} ({batch['status']})"
    return None


def has_unresolved_batches(manifest: Mapping[str, Any]) -> bool:
    """True when the manifest holds any active, uncertain or parked batch.

    These are the batches reconcile can still resolve (mark landed, uncertain
    or release after a confirmed abort); the eligibility gate forces the train
    to run while any exist so reconciliation cannot be starved by the very
    reservations it is meant to observe or release.
    """
    return any(batch["status"] in UNRESOLVED_BATCH_STATUSES for batch in manifest["batches"].values())


def exclusion_reason(
    manifest: Mapping[str, Any],
    *,
    number: int | None = None,
    head_sha: str | None = None,
    head_ref: str | None = None,
    labels: Iterable[str] | None = None,
) -> str | None:
    """Return the reason admission must exclude this PR, or None when admissible.

    Validates the manifest first: a malformed or partial state raises rather
    than allowing admission on unknown state (fail closed).
    """
    state = validate_manifest(dict(manifest))
    label_set = {str(label) for label in labels} if labels is not None else set()
    if head_sha is not None and not isinstance(head_sha, str):
        raise ManifestInvalidError("head_sha must be a string or None")
    if head_sha:
        _require_sha(head_sha, "head_sha")
    # Batch-artefact PRs (registered, abandoned or detected by namespace/label).
    if is_batch_artefact(head_ref, label_set):
        return f"batch-artefact PR (head ref {head_ref!r} / labels {sorted(label_set)}); never a train source"
    for artefact in state["artefacts"].values():
        if number is not None and artefact["number"] == number:
            return f"batch-artefact PR #{number} ({artefact['status']}); never a train source"
        if head_sha and artefact["head_sha"] == head_sha:
            return f"batch-artefact revision {head_sha} (PR #{artefact['number']} {artefact['status']})"
    landed = landed_revision_reason(state, number=number, head_sha=head_sha or None)
    if landed is not None:
        return landed
    return reserved_source_reason(state, number=number, head_sha=head_sha or None)


# ---------------------------------------------------------------------------
# Git-backed durable state branch
# ---------------------------------------------------------------------------


def _validate_git_ref_name(value: str, field: str) -> str:
    if not isinstance(value, str) or not _BRANCH_RE.match(value) or ".." in value or value.startswith("-"):
        raise BatchStateError(f"{field} has an invalid git ref/branch name: {value!r}")
    return value


def _validate_remote_name(value: str) -> str:
    if not isinstance(value, str) or not _REMOTE_RE.match(value) or value.startswith("-"):
        raise BatchStateError(f"remote has an invalid git remote name: {value!r}")
    return value


def _validate_state_file_name(value: str) -> str:
    if not isinstance(value, str) or not _STATE_FILE_RE.match(value):
        raise BatchStateError(f"state file path in the state branch must be a single safe filename: {value!r}")
    return value


def _git_env(extra: Mapping[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    env.setdefault("GIT_AUTHOR_NAME", "merge-train-state")
    env.setdefault("GIT_AUTHOR_EMAIL", "merge-train-state@farna.dev")
    env.setdefault("GIT_COMMITTER_NAME", "merge-train-state")
    env.setdefault("GIT_COMMITTER_EMAIL", "merge-train-state@farna.dev")
    if extra:
        env.update(extra)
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
        raise BatchStateError(f"git {' '.join(args)} could not run: {exc}") from exc


def _git_stdout_text(proc: subprocess.CompletedProcess[bytes], context: str) -> str:
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", errors="replace").strip()[:500]
        raise BatchStateError(f"{context} failed (git exit {proc.returncode}): {detail}")
    try:
        return proc.stdout.decode("utf-8").strip()
    except UnicodeDecodeError as exc:
        raise BatchStateError(f"{context} produced non-UTF-8 output: {exc}") from exc


def fetch_state_from_git(
    repo_root: str | Path,
    *,
    remote: str = "origin",
    branch: str = "merge-train-state",
    path_in_branch: str = STATE_BRANCH_FILE,
) -> tuple[dict[str, Any], str]:
    """Fetch the durable manifest from ``remote``/``branch``.

    Returns ``(manifest, ref_sha)``. A missing branch is the initial empty
    manifest with ref ``""``. An existing branch whose state file is missing,
    oversized or malformed fails closed.
    """
    root = Path(repo_root).resolve()
    remote = _validate_remote_name(remote)
    branch = _validate_git_ref_name(branch, "branch")
    path_in_branch = _validate_state_file_name(path_in_branch)
    ls = _run_git(root, ["ls-remote", "--heads", remote, f"refs/heads/{branch}"])
    ls_out = _git_stdout_text(ls, f"git ls-remote {remote} refs/heads/{branch}")
    if not ls_out:
        return initial_manifest(), ""
    first_line = ls_out.splitlines()[0]
    parts = first_line.split()
    if len(parts) < 2:
        raise BatchStateError(f"git ls-remote returned a malformed line for {branch!r}: {first_line!r}")
    ref_sha = _require_sha(parts[0], "state branch ref SHA")
    fetch = _run_git(root, ["fetch", "--no-tags", remote, f"+refs/heads/{branch}:refs/remotes/{remote}/{branch}"])
    _git_stdout_text(fetch, f"git fetch {remote} {branch}")
    show = _run_git(root, ["show", f"refs/remotes/{remote}/{branch}:{path_in_branch}"])
    if show.returncode != 0:
        detail = show.stderr.decode("utf-8", errors="replace").strip()[:300]
        raise BatchStateError(f"state branch {branch!r} exists but {path_in_branch!r} cannot be read (partial state, fail closed): {detail}")
    raw = show.stdout
    if len(raw) > MAX_MANIFEST_BYTES:
        raise BatchStateError(f"manifest in state branch exceeds the maximum size {MAX_MANIFEST_BYTES} bytes")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ManifestInvalidError(f"state branch manifest is not UTF-8: {exc}") from exc
    manifest = parse_manifest_text(text, source=f"{remote}/{branch}:{path_in_branch}")
    return manifest, ref_sha


def write_state_to_git(
    repo_root: str | Path,
    *,
    remote: str,
    branch: str,
    path_in_branch: str,
    manifest: Mapping[str, Any],
    expected_ref: str,
    message: str,
) -> str:
    """Commit the manifest to the state branch and push with a lease precondition.

    ``expected_ref`` is the branch tip the caller observed (empty when the
    branch did not exist). A moved remote ref is rejected by
    ``--force-with-lease`` so a second writer can never overwrite state.
    """
    root = Path(repo_root).resolve()
    remote = _validate_remote_name(remote)
    branch = _validate_git_ref_name(branch, "branch")
    path_in_branch = _validate_state_file_name(path_in_branch)
    expected_ref = _require_sha(expected_ref, "expected_ref") if expected_ref else ""
    if not isinstance(message, str) or not message.strip():
        raise BatchStateError("state commit message must be non-empty")
    data = serialize_manifest(manifest)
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
    """Read the last observed state-branch ref SHA from the sidecar ref file."""
    file_path = Path(path)
    if not file_path.exists():
        return None
    raw = _read_bounded_bytes(file_path, max_bytes=256, label="state ref file")
    try:
        text = raw.decode("utf-8").strip()
    except UnicodeDecodeError as exc:
        raise BatchStateError(f"state ref file {file_path} is not UTF-8: {exc}") from exc
    if not text:
        return ""
    return _require_sha(text, "state ref file SHA")


def write_state_ref(path: str | Path, ref: str) -> None:
    if ref:
        _require_sha(ref, "state ref SHA")
    _atomic_write_bytes(Path(path), (ref + "\n").encode("utf-8"))


def _save_state_and_ref(state_path: str | Path, ref_path: str | Path, manifest: Mapping[str, Any], ref: str) -> None:
    save_manifest(state_path, manifest)
    write_state_ref(ref_path, ref)


def _ensure_state_local(
    state_path: str | Path,
    ref_path: str | Path,
    *,
    repo_root: str | Path,
    remote: str,
    branch: str,
    path_in_branch: str,
) -> tuple[dict[str, Any], str]:
    """Return local state + expected ref, fetching the state branch when needed."""
    state_file = Path(state_path)
    ref_file = Path(ref_path)
    if state_file.exists() and ref_file.exists():
        manifest = load_manifest(state_file)
        ref = read_state_ref(ref_file)
        if ref is None:
            raise BatchStateError(f"state ref file {ref_file} is missing while state exists")
        return manifest, ref
    manifest, ref = fetch_state_from_git(repo_root, remote=remote, branch=branch, path_in_branch=path_in_branch)
    _save_state_and_ref(state_file, ref_file, manifest, ref)
    return manifest, ref


def _push_if_changed(
    state_path: str | Path,
    ref_path: str | Path,
    *,
    repo_root: str | Path,
    remote: str,
    branch: str,
    path_in_branch: str,
    previous_ref: str,
    message: str,
) -> str:
    manifest = load_manifest(state_path)
    new_ref = write_state_to_git(
        repo_root,
        remote=remote,
        branch=branch,
        path_in_branch=path_in_branch,
        manifest=manifest,
        expected_ref=previous_ref,
        message=message,
    )
    write_state_ref(ref_path, new_ref)
    return new_ref


# ---------------------------------------------------------------------------
# Reconciliation observation (git ancestry against main)
# ---------------------------------------------------------------------------


def _resolve_commit(repo_root: Path, rev: str) -> str | None:
    proc = _run_git(repo_root, ["rev-parse", "--verify", "-q", f"{rev}^{{commit}}"])
    if proc.returncode != 0:
        return None
    try:
        return proc.stdout.decode("utf-8").strip() or None
    except UnicodeDecodeError:
        return None


def _is_ancestor(repo_root: Path, ancestor: str, descendant: str) -> bool:
    proc = _run_git(repo_root, ["merge-base", "--is-ancestor", ancestor, descendant])
    if proc.returncode == 0:
        return True
    if proc.returncode == 1:
        return False
    detail = proc.stderr.decode("utf-8", errors="replace").strip()[:300]
    raise BatchStateError(f"could not determine whether {ancestor} is an ancestor of {descendant}: {detail}")


def _observed_landing_commit(repo_root: Path, candidate: str, main_sha: str) -> str:
    if candidate == main_sha:
        return main_sha
    proc = _run_git(repo_root, ["rev-list", "--ancestry-path", "--reverse", f"{candidate}..{main_sha}"])
    output = _git_stdout_text(proc, f"git rev-list --ancestry-path {candidate}..{main_sha}")
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    if lines:
        return _require_sha(lines[0], "observed landing commit")
    return main_sha


def _squash_landings_by_pr(repo_root: Path, base_sha: str, main_sha: str) -> dict[int, str]:
    """Map PR numbers squash-merged onto main in ``base_sha..main_sha`` to their commit."""
    proc = _run_git(repo_root, ["log", "--format=%H%x1f%s%x1e", f"{base_sha}..{main_sha}"])
    output = _git_stdout_text(proc, f"git log {base_sha}..{main_sha}")
    found: dict[int, str] = {}
    for raw_record in output.split("\x1e"):
        record = raw_record.strip()
        if not record:
            continue
        sha, sep, subject = record.partition("\x1f")
        if not sep:
            continue
        sha = _require_sha(sha.strip(), "landed squash commit SHA")
        subject = subject.strip()
        match = re.search(r"\(#(\d+)\)$", subject) or re.match(r"squash! Merge PR #(\d+)\b", subject)
        if match:
            found.setdefault(int(match.group(1)), sha)
    return found


def _resolve_landed_main_sha(root: Path, main_ref: str) -> str:
    _validate_git_ref_name(main_ref, "main_ref")
    shallow = _git_stdout_text(_run_git(root, ["rev-parse", "--is-shallow-repository"]), "git rev-parse --is-shallow-repository")
    if shallow == "true":
        raise BatchStateError("repository is shallow; landing reconciliation requires full main history (fetch-depth: 0)")
    main_sha = _resolve_commit(root, main_ref)
    if main_sha is None:
        raise BatchStateError(f"could not resolve main ref {main_ref!r}")
    return main_sha


def _observe_ancestry_landings(root: Path, batch: Mapping[str, Any], main_sha: str) -> dict[str, str]:
    observed: dict[str, str] = {}
    for candidate in _batch_candidate_commits(batch):
        if _resolve_commit(root, candidate) is None:
            continue
        if _is_ancestor(root, candidate, main_sha):
            observed[candidate] = _observed_landing_commit(root, candidate, main_sha)
    return observed


def _squash_landings_cached(
    root: Path,
    base_sha: str,
    main_sha: str,
    squash_cache: dict[str, dict[int, str]],
) -> dict[int, str]:
    squash_by_pr = squash_cache.get(base_sha)
    if squash_by_pr is None:
        squash_by_pr = _squash_landings_by_pr(root, base_sha, main_sha)
        squash_cache[base_sha] = squash_by_pr
    return squash_by_pr


def _observe_squash_landings(
    root: Path,
    batch: Mapping[str, Any],
    main_sha: str,
    squash_cache: dict[str, dict[int, str]],
) -> dict[str, str]:
    base_sha = _resolve_commit(root, batch["base_sha"])
    if base_sha is None:
        raise BatchStateError(f"could not resolve batch base_sha {batch['base_sha']!r} for landing observation")
    squash_by_pr = _squash_landings_cached(root, base_sha, main_sha, squash_cache)
    observed: dict[str, str] = {}
    for source in batch["sources"]:
        landing_sha = squash_by_pr.get(int(source["number"]))
        if landing_sha is None:
            continue
        for candidate in _source_candidate_commits(source):
            observed.setdefault(candidate, landing_sha)
    return observed


def observe_landed_commits(
    repo_root: str | Path,
    manifest: Mapping[str, Any],
    *,
    main_ref: str = DEFAULT_MAIN_REF,
) -> dict[str, str]:
    """Map recorded batch commits that are observed on main to the landing commit.

    The merge queue lands each source PR with ``gh pr merge --squash``, which
    creates a per-PR squash commit on main whose subject ends in ``(#<PR>)``;
    the train's composed commits are never ancestors of main in that flow. Both
    that per-PR squash observation and the ancestry observation (for a direct
    train merge) are returned.
    """
    root = Path(repo_root).resolve()
    main_sha = _resolve_landed_main_sha(root, main_ref)
    landed: dict[str, str] = {}
    squash_cache: dict[str, dict[int, str]] = {}
    for batch in manifest["batches"].values():
        if batch["status"] not in UNRESOLVED_BATCH_STATUSES:
            continue
        landed.update(_observe_ancestry_landings(root, batch, main_sha))
        for candidate, landing_sha in _observe_squash_landings(root, batch, main_sha, squash_cache).items():
            landed.setdefault(candidate, landing_sha)
    return landed


# ---------------------------------------------------------------------------
# Admission / manifest source extraction shared by the CLI
# ---------------------------------------------------------------------------


def reserve_sources_from_manifest(
    state: dict[str, Any],
    *,
    manifest: Mapping[str, Any],
    batch_id: str,
    base_sha: str,
) -> dict[str, Any]:
    """Reserve the admitted sources from an admission manifest (up to 8)."""
    admitted = manifest.get("admitted")
    if not isinstance(admitted, list):
        raise ManifestInvalidError("train manifest 'admitted' must be a list")
    if not admitted:
        return {"changed": False, "batch_id": batch_id, "reserved_count": 0, "status": "not_admitted"}
    if len(admitted) > MAX_SOURCES:
        raise BatchStateError(f"train manifest admitted {len(admitted)} PRs; the durable batch supports at most {MAX_SOURCES}")
    sources: list[dict[str, Any]] = []
    seen_numbers: set[int] = set()
    seen_heads: set[str] = set()
    for index, record in enumerate(admitted):
        if not isinstance(record, dict):
            raise ManifestInvalidError(f"train manifest admitted[{index}] must be an object")
        number = _validate_pr_number(record.get("number"), f"admitted[{index}].number")
        head_sha = record.get("head_sha")
        if not isinstance(head_sha, str) or not head_sha:
            raise BatchStateError(f"admitted PR #{number} carries no pinned reviewed head_sha; refusing to reserve an unpinned source")
        head_sha = _require_sha(head_sha, f"admitted[{index}].head_sha")
        if number in seen_numbers:
            raise ManifestInvalidError(f"train manifest admitted duplicate PR #{number}")
        if head_sha in seen_heads:
            raise ManifestInvalidError(f"train manifest admitted duplicate revision {head_sha}")
        seen_numbers.add(number)
        seen_heads.add(head_sha)
        sources.append({"number": number, "head_sha": head_sha})
    return reserve_sources(state, batch_id, base_sha=base_sha, sources=sources)


def _resolve_base_sha(repo_root: Path) -> str:
    for ref in ("refs/remotes/origin/main", DEFAULT_MAIN_REF, "HEAD"):
        resolved = _resolve_commit(repo_root, ref)
        if resolved is not None:
            return resolved
    raise BatchStateError("could not resolve origin/main or HEAD for the batch base SHA")


def _parse_merged_prs(raw: str) -> list[int]:
    if not raw.strip():
        return []
    numbers: list[int] = []
    for token in re.split(r"[\s,]+", raw.strip()):
        if not token:
            continue
        if not re.fullmatch(r"\d+", token):
            raise BatchStateError(f"merged PR list contains a non-numeric token {token!r}")
        number = int(token)
        if number < 1:
            raise BatchStateError(f"merged PR list contains a non-positive number {token!r}")
        numbers.append(number)
    return numbers


def _parse_squash_commits_from_log(repo_root: Path, base_sha: str, batch_head: str, source_numbers: set[int]) -> dict[int, str]:
    proc = _run_git(repo_root, ["log", "--reverse", "--format=%H%x1f%B%x1e", f"{base_sha}..{batch_head}"])
    output = _git_stdout_text(proc, f"git log {base_sha}..{batch_head}")
    found: dict[int, str] = {}
    for raw_record in output.split("\x1e"):
        record = raw_record.strip("\n")
        if not record:
            continue
        sha, sep, message = record.partition("\x1f")
        if not sep:
            continue
        sha = _require_sha(sha.strip(), "squash commit SHA")
        match = re.search(r"^squash! Merge PR #(\d+)\b", message, flags=re.MULTILINE)
        if not match:
            continue
        number = int(match.group(1))
        if number in source_numbers:
            found[number] = sha
    return found


def _write_github_output(path: str, pairs: Sequence[tuple[str, str]]) -> None:
    if not path:
        return
    with Path(path).open("a", encoding="utf-8") as handle:
        handle.writelines(f"{key}={value}\n" for key, value in pairs)


# ---------------------------------------------------------------------------
# CLI handlers
# ---------------------------------------------------------------------------


def _cmd_fetch(args: argparse.Namespace) -> int:
    manifest, ref = fetch_state_from_git(args.repo_root, remote=args.remote, branch=args.branch, path_in_branch=args.path_in_branch)
    _save_state_and_ref(args.state, args.ref_file, manifest, ref)
    print(f"batch_state: fetched state ref={ref or 'none'} revision={manifest['revision']} batches={len(manifest['batches'])}")
    return 0


def _cmd_reconcile(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    main_ref = args.main_ref
    main_branch = main_ref.removeprefix("origin/") if main_ref.startswith("origin/") else main_ref
    fetch_main = _run_git(repo_root, ["fetch", "--no-tags", args.remote, main_branch])
    _git_stdout_text(fetch_main, f"git fetch {args.remote} {main_branch}")
    manifest, ref = fetch_state_from_git(repo_root, remote=args.remote, branch=args.branch, path_in_branch=args.path_in_branch)
    landed_commits = observe_landed_commits(repo_root, manifest, main_ref=main_ref)
    result = reconcile_state(manifest, landed_commits=landed_commits, live_batch_ids=args.live_batch or [])
    new_ref = ref
    if result.get("changed"):
        save_manifest(args.state, manifest)
        new_ref = write_state_to_git(
            repo_root,
            remote=args.remote,
            branch=args.branch,
            path_in_branch=args.path_in_branch,
            manifest=manifest,
            expected_ref=ref,
            message=f"batch_state: reconcile {len(result['landed'])} landed, {len(result['uncertain'])} uncertain",
        )
    write_state_ref(args.ref_file, new_ref)
    save_manifest(args.state, manifest)
    _write_github_output(
        args.github_output,
        [
            ("state_ref", new_ref),
            ("reconciled", "true" if result.get("changed") else "false"),
            ("uncertain_batches", ",".join(result["uncertain"])),
            ("landed_batches", ",".join(result["landed"])),
        ],
    )
    print(f"batch_state: reconciled landed={result['landed']} uncertain={result['uncertain']} active={result['active']} parked={result['parked']} aborted={result['aborted']} revision={manifest['revision']}")
    return 0


def _cmd_reserve(args: argparse.Namespace) -> int:
    train_manifest = parse_bounded_json(args.manifest, label="train manifest")
    if not isinstance(train_manifest, dict):
        raise ManifestInvalidError("train manifest must be a JSON object")
    admitted = train_manifest.get("admitted")
    if not isinstance(admitted, list):
        raise ManifestInvalidError("train manifest 'admitted' must be a list")
    if not admitted:
        _write_github_output(args.github_output, [("reserved_count", "0"), ("reservation_changed", "false"), ("batch_id", args.batch_id)])
        print("batch_state: nothing admitted; no reservation taken")
        return 0
    if len(admitted) > MAX_SOURCES:
        raise BatchStateError(f"train manifest admitted {len(admitted)} PRs; the durable batch supports at most {MAX_SOURCES}")
    repo_root = Path(args.repo_root).resolve()
    base_sha = args.base_sha or _resolve_base_sha(repo_root)
    manifest, ref = _ensure_state_local(
        args.state,
        args.ref_file,
        repo_root=repo_root,
        remote=args.remote,
        branch=args.branch,
        path_in_branch=args.path_in_branch,
    )
    with FileLock(_lock_path_for(args.state)):
        manifest = load_manifest(args.state)
        result = reserve_sources_from_manifest(manifest, manifest=train_manifest, batch_id=args.batch_id, base_sha=base_sha)
        new_ref = ref
        if result.get("changed"):
            save_manifest(args.state, manifest)
            new_ref = write_state_to_git(
                repo_root,
                remote=args.remote,
                branch=args.branch,
                path_in_branch=args.path_in_branch,
                manifest=manifest,
                expected_ref=ref,
                message=f"batch_state: reserve batch {args.batch_id} ({result['reserved_count']} source(s))",
            )
            write_state_ref(args.ref_file, new_ref)
    _write_github_output(
        args.github_output,
        [
            ("batch_id", args.batch_id),
            ("reserved_count", str(result["reserved_count"])),
            ("reservation_changed", "true" if result.get("changed") else "false"),
            ("state_ref", new_ref),
        ],
    )
    print(f"batch_state: reserved batch {args.batch_id} sources={result['reserved_count']} changed={bool(result.get('changed'))} ref={new_ref or 'none'}")
    return 0


def _resolve_branch_commit(repo_root: Path, branch_ref: str, remote: str) -> str:
    candidates = [f"refs/heads/{branch_ref}", f"refs/remotes/{remote}/{branch_ref}", f"{remote}/{branch_ref}"]
    for candidate in candidates:
        resolved = _resolve_commit(repo_root, candidate)
        if resolved is not None:
            return resolved
    raise BatchStateError(f"could not resolve train branch {branch_ref!r} to a commit")


def _cmd_record_build(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    manifest, ref = _ensure_state_local(
        args.state,
        args.ref_file,
        repo_root=repo_root,
        remote=args.remote,
        branch=args.branch,
        path_in_branch=args.path_in_branch,
    )
    branch_ref = _validate_git_ref_name(args.branch_ref, "branch_ref")
    batch_head = _resolve_branch_commit(repo_root, branch_ref, args.remote)
    train_state: dict[str, Any] | None = None
    if args.train_state:
        raw_train_state = parse_bounded_json(args.train_state, label="train state")
        if not isinstance(raw_train_state, dict):
            raise ManifestInvalidError("train state must be a JSON object")
        train_state = raw_train_state
    with FileLock(_lock_path_for(args.state)):
        manifest = load_manifest(args.state)
        batch = _get_batch(manifest, args.batch_id)
        source_numbers = {int(source["number"]) for source in batch["sources"]}
        merged_prs: set[int] = set(source_numbers)
        if train_state is not None:
            raw_merged = train_state.get("merged_prs")
            if not isinstance(raw_merged, list) or not all(_is_int(item) for item in raw_merged):
                raise ManifestInvalidError("train state merged_prs must be a list of PR numbers")
            merged_prs = {int(item) for item in raw_merged}
        found = _parse_squash_commits_from_log(repo_root, batch["base_sha"], batch_head, source_numbers)
        missing = sorted((source_numbers & merged_prs) - set(found))
        if missing:
            raise BatchStateError(f"could not find a squash commit on the train branch for merged PR(s) {missing}")
        result_squash = record_squash_commits(manifest, args.batch_id, found)
        result_attempt = record_validation_attempt(manifest, args.batch_id, args.attempt_key, outcome=ATTEMPT_STARTED, head_sha=batch_head)
        changed = bool(result_squash.get("changed") or result_attempt.get("changed"))
        new_ref = ref
        if changed:
            save_manifest(args.state, manifest)
            new_ref = write_state_to_git(
                repo_root,
                remote=args.remote,
                branch=args.branch,
                path_in_branch=args.path_in_branch,
                manifest=manifest,
                expected_ref=ref,
                message=f"batch_state: record build head {batch_head} for {args.batch_id}",
            )
            write_state_ref(args.ref_file, new_ref)
    _write_github_output(args.github_output, [("batch_head", batch_head), ("state_ref", new_ref)])
    print(f"batch_state: recorded build head={batch_head} squash_commits={result_squash.get('recorded', 0)} changed={changed}")
    return 0


def _run_simple_transition(
    args: argparse.Namespace,
    operation: Callable[[dict[str, Any]], dict[str, Any]],
    *,
    message: str,
) -> dict[str, Any]:
    repo_root = Path(args.repo_root).resolve()
    manifest, ref = _ensure_state_local(
        args.state,
        args.ref_file,
        repo_root=repo_root,
        remote=args.remote,
        branch=args.branch,
        path_in_branch=args.path_in_branch,
    )
    with FileLock(_lock_path_for(args.state)):
        manifest = load_manifest(args.state)
        result = operation(manifest)
        new_ref = ref
        if result.get("changed"):
            save_manifest(args.state, manifest)
            new_ref = write_state_to_git(
                repo_root,
                remote=args.remote,
                branch=args.branch,
                path_in_branch=args.path_in_branch,
                manifest=manifest,
                expected_ref=ref,
                message=message,
            )
            write_state_ref(args.ref_file, new_ref)
    _write_github_output(
        getattr(args, "github_output", ""),
        [("changed", "true" if result.get("changed") else "false"), ("state_ref", new_ref)],
    )
    return result


def _cmd_record_approval(args: argparse.Namespace) -> int:
    result = _run_simple_transition(
        args,
        lambda manifest: record_approval(manifest, args.batch_id, batch_head=args.batch_head, approver=args.approver),
        message=f"batch_state: record approval for {args.batch_id}",
    )
    print(f"batch_state: approval batch={args.batch_id} changed={bool(result.get('changed'))}")
    return 0


def _cmd_record_repair(args: argparse.Namespace) -> int:
    result = _run_simple_transition(
        args,
        lambda manifest: record_repair(manifest, args.batch_id, repair_commit=args.repair_commit, batch_head=args.batch_head),
        message=f"batch_state: record repair for {args.batch_id}",
    )
    print(f"batch_state: repair batch={args.batch_id} changed={bool(result.get('changed'))}")
    return 0


def _cmd_record_landing(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    manifest, ref = _ensure_state_local(
        args.state,
        args.ref_file,
        repo_root=repo_root,
        remote=args.remote,
        branch=args.branch,
        path_in_branch=args.path_in_branch,
    )
    with FileLock(_lock_path_for(args.state)):
        manifest = load_manifest(args.state)
        result: dict[str, Any]
        if args.merged_prs is not None:
            merged = set(_parse_merged_prs(args.merged_prs))
            batch = _get_batch(manifest, args.batch_id)
            batch_numbers = {int(source["number"]) for source in batch["sources"]}
            batch_merged = batch_numbers & merged
            if not batch_merged:
                result = abort_batch(
                    manifest,
                    args.batch_id,
                    confirmed=True,
                    reason=f"confirmed non-landing: none of {sorted(batch_numbers)} present in merged set {sorted(merged)}",
                )
                message = f"batch_state: confirmed non-landing abort of {args.batch_id}"
            elif batch_merged != batch_numbers:
                result = record_partial_landing(
                    manifest,
                    args.batch_id,
                    landing_commit=args.landing_commit,
                    merged_prs=batch_merged,
                    approver=args.approver,
                )
                message = f"batch_state: record partial landing {args.landing_commit} for {args.batch_id}"
            else:
                result = record_landing(manifest, args.batch_id, landing_commit=args.landing_commit, approver=args.approver)
                message = f"batch_state: record landing {args.landing_commit} for {args.batch_id}"
        else:
            result = record_landing(manifest, args.batch_id, landing_commit=args.landing_commit, approver=args.approver)
            message = f"batch_state: record landing {args.landing_commit} for {args.batch_id}"
        changed = bool(result.get("changed"))
        new_ref = ref
        if changed:
            save_manifest(args.state, manifest)
            new_ref = write_state_to_git(
                repo_root,
                remote=args.remote,
                branch=args.branch,
                path_in_branch=args.path_in_branch,
                manifest=manifest,
                expected_ref=ref,
                message=message,
            )
            write_state_ref(args.ref_file, new_ref)
    status = str(manifest["batches"][args.batch_id]["status"])
    _write_github_output(
        args.github_output,
        [
            ("landed", "true" if status in {BATCH_LANDED, BATCH_PARTIALLY_LANDED} else "false"),
            ("batch_status", status),
            ("state_ref", new_ref),
            ("changed", "true" if changed else "false"),
        ],
    )
    print(f"batch_state: landing transition batch={args.batch_id} status={status} changed={changed}")
    return 0


def _cmd_abort(args: argparse.Namespace) -> int:
    if not args.confirmed:
        raise BatchStateError("abort requires --confirmed; reservations are released only on a confirmed abort")
    result = _run_simple_transition(
        args,
        lambda manifest: abort_batch(manifest, args.batch_id, confirmed=True, reason=args.reason),
        message=f"batch_state: confirmed abort of {args.batch_id}",
    )
    print(f"batch_state: aborted batch {args.batch_id} released={result.get('released', 0)} changed={bool(result.get('changed'))}")
    return 0


def _add_state_args(parser: argparse.ArgumentParser, *, require_git: bool = True) -> None:
    parser.add_argument("--state", required=True, help="local durable state file path")
    parser.add_argument("--ref-file", required=True, help="sidecar file holding the observed state-branch ref SHA")
    parser.add_argument("--repo-root", default=".")
    if require_git:
        parser.add_argument("--remote", default="origin")
        parser.add_argument("--branch", default="merge-train-state")
        parser.add_argument("--path-in-branch", default=STATE_BRANCH_FILE)
    parser.add_argument("--github-output", default="")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Durable merge-train batch manifest and reservations (FAR-3470)")
    sub = parser.add_subparsers(dest="command", required=True)

    fetch_parser = sub.add_parser("fetch", help="Fetch the durable state branch into local files")
    _add_state_args(fetch_parser)
    fetch_parser.set_defaults(func=_cmd_fetch)

    reconcile_parser = sub.add_parser("reconcile", help="Reconcile active/uncertain/landed batches before admitting")
    _add_state_args(reconcile_parser)
    reconcile_parser.add_argument("--main-ref", default=DEFAULT_MAIN_REF)
    reconcile_parser.add_argument("--live-batch", action="append", default=[])
    reconcile_parser.set_defaults(func=_cmd_reconcile)

    reserve_parser = sub.add_parser("reserve", help="Atomically reserve the admitted sources in the durable manifest")
    _add_state_args(reserve_parser)
    reserve_parser.add_argument("--manifest", required=True, help="admission train manifest JSON")
    reserve_parser.add_argument("--batch-id", required=True)
    reserve_parser.add_argument("--base-sha", default="")
    reserve_parser.set_defaults(func=_cmd_reserve)

    build_parser = sub.add_parser("record-build", help="Record the composed batch head, squash commits and validation start")
    _add_state_args(build_parser)
    build_parser.add_argument("--batch-id", required=True)
    build_parser.add_argument("--branch-ref", required=True)
    build_parser.add_argument("--attempt-key", required=True)
    build_parser.add_argument("--train-state", default="")
    build_parser.set_defaults(func=_cmd_record_build)

    approval_parser = sub.add_parser("record-approval", help="Record an approval binding the combined batch head")
    _add_state_args(approval_parser)
    approval_parser.add_argument("--batch-id", required=True)
    approval_parser.add_argument("--batch-head", required=True)
    approval_parser.add_argument("--approver", required=True)
    approval_parser.set_defaults(func=_cmd_record_approval)

    repair_parser = sub.add_parser("record-repair", help="Record the single repair commit and new batch head")
    _add_state_args(repair_parser)
    repair_parser.add_argument("--batch-id", required=True)
    repair_parser.add_argument("--repair-commit", required=True)
    repair_parser.add_argument("--batch-head", required=True)
    repair_parser.set_defaults(func=_cmd_record_repair)

    landing_parser = sub.add_parser("record-landing", help="Record the final landing commit (or abort a partial landing)")
    _add_state_args(landing_parser)
    landing_parser.add_argument("--batch-id", required=True)
    landing_parser.add_argument("--landing-commit", required=True)
    landing_parser.add_argument("--approver", default=None)
    landing_parser.add_argument("--merged-prs", default=None, help="space/comma separated PR numbers merged")
    landing_parser.set_defaults(func=_cmd_record_landing)

    abort_parser = sub.add_parser("abort", help="Confirmed abort: release the batch's reservations")
    _add_state_args(abort_parser)
    abort_parser.add_argument("--batch-id", required=True)
    abort_parser.add_argument("--reason", required=True)
    abort_parser.add_argument("--confirmed", action="store_true")
    abort_parser.set_defaults(func=_cmd_abort)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except BatchStateError as exc:
        print(f"::error::batch_state: {exc}", file=sys.stderr)
        return 1
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"::error::batch_state: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
