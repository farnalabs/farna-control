#!/usr/bin/env python3
"""Durable merge-train batch manifest, source reservations and crash recovery.

FAR-3470 (ADR 074). This module is the single source of truth for which pull
request revisions a merge-train batch has reserved, validated, landed or
released. It is deliberately dependency-free (standard library only) so the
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

``artefacts`` is additive and optional: a legacy schema_version-1 manifest
written before batch artefacts existed (the live merge-train-state manifest)
validates with an empty artefact map and is materialised on its next write.

A batch record holds the base main SHA, 1..8 admitted source revisions pinned
to their reviewed commit SHAs (``head_sha``), each source's squash commit, the
combined batch head, bounded validation attempts, the approval binding the
exact combined batch head, the final landing commit and the manifest revision
at which the batch was created (deterministic retention ordering). FAR-3472
adds optional authority-transfer and late-event audit records bound to that
exact head and the pinned source revisions. Transitions are idempotent and
confined to one locked writer transaction; a missing, malformed, partial or
internally inconsistent manifest is rejected (fail closed) rather than
interpreted.

Terminal batches (landed, partially landed and aborted) are bounded by
``MAX_RETAINED_TERMINAL_BATCHES`` and pruned oldest-first on every write
(aborted first, then partially landed, then landed), so the hard ``MAX_BATCHES``
safety cap is never reached by normal train history. Unresolved batches
(active/uncertain) are never pruned: only a confirmed abort releases them.

In CI the manifest lives on a dedicated state branch, updated under the
workflow-level ``merge-queue`` concurrency lock with a force-with-lease
precondition (single writer). The ``fetch``/``reconcile``/``reserve``/
``record-build``/``record-landing``/``abort`` subcommands implement that store;
the pure functions (``reserve_sources``, ``record_validation_attempt``,
``record_landing``, ``reconcile_state``, ``exclusion_reason``, ...) are what the
admission and eligibility scripts call.

Reservation and exclusion
=========================

Reservations are taken atomically before validation. A source PR is excluded
from admission while it is reserved by an active/uncertain batch, when its
exact commit revision already landed (a newer head on the same source branch is
new work and must pass fresh eligibility and review), or when it is a
batch-artefact PR (carrying the batch-artefact branch prefix or label). Landed
revisions are never re-admitted. Revisions are reserved only while they remain part of a batch composition; a
build can exclude an admitted source (a migration-head collision, or a PR with
no changes to merge), which records that source explicitly ``released`` and
drops its squash commit. Released sources keep no reservation and stay outside
the batch's composition, landing and delivery. Other reservations are released
only by a confirmed abort, or for the sources a partially landed batch excluded
(recorded released, while the merged sources stay landed), never by an unknown
state.

Crash recovery
==============

``reconcile_state`` reconciles active/uncertain/landed batches against
observed landing commits before any new admission. Per-PR squash landings on
main are observed by matching each recorded source squash commit's patch-id
against the commits on main since the batch base (never by commit subject),
and composed train commits are observed by ancestry. An active batch observed
on main is marked landed (idempotently, without a second reservation or
landing); a partial observation marks the merged sources landed and releases
the rest. An active batch with no live run and no landing evidence becomes
``uncertain`` and keeps its reservations; unknown/conflicting state fails
closed. An uncertain batch is surfaced loudly by the workflow, and an operator
can confirm its abort (workflow_dispatch ``abort_batch_id`` or the CLI
``abort --confirmed``) to release the reservations.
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
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Self, cast

SCHEMA_VERSION = 1
MAX_SOURCES = 8
MAX_BATCHES = 256
MAX_RETAINED_TERMINAL_BATCHES = 64
MAX_VALIDATION_ATTEMPTS = 64
MAX_MANIFEST_BYTES = 512 * 1024
MAX_INPUT_BYTES = 1024 * 1024
MAX_REASON_LENGTH = 500
MAX_APPROVER_LENGTH = 128
MAX_ATTEMPT_KEY_LENGTH = 128
MAX_BATCH_ID_LENGTH = 128
MAX_ARTEFACTS = 512
MAX_LATE_EVENTS = 128
MAX_EVENT_FIELD_LENGTH = 500
MAX_TIMESTAMP_LENGTH = 64
GIT_TIMEOUT_SECONDS = 120
STATE_BRANCH_FILE = "batch_state.json"
DEFAULT_MAIN_REF = "origin/main"
_SHA256_PATTERN = r"[0-9a-f]{64}"

#: Head-branch prefix reserved for batch automation branches (merge-queue.yml
#: names its temporary train branch from the batch identity).
BATCH_BRANCH_PREFIX = "merge-train-"
#: Label identifying a PR that is itself a batch artefact, never a source.
BATCH_ARTEFACT_LABEL = "merge-train-artefact"
#: The dedicated single-writer branch storing the durable manifest.
STATE_BRANCH_NAME = "merge-train-state"
#: The machine-controlled GitHub identity that authors reserved batch PRs.
#: A human or PAT-authored PR cannot carry this login, so workflows verifying
#: it are checking an identity that cannot be edited on the PR.
BATCH_PR_AUTHOR_LOGIN = "github-actions[bot]"

BATCH_ACTIVE = "active"
BATCH_UNCERTAIN = "uncertain"
BATCH_PARKED = "parked"
BATCH_PARTITIONED = "partitioned"
BATCH_LANDED = "landed"
BATCH_PARTIALLY_LANDED = "partially_landed"
BATCH_ABORTED = "aborted"
BATCH_STATUSES = frozenset({BATCH_ACTIVE, BATCH_UNCERTAIN, BATCH_PARKED, BATCH_PARTITIONED, BATCH_LANDED, BATCH_PARTIALLY_LANDED, BATCH_ABORTED})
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

MANIFEST_KEYS = frozenset({"schema_version", "revision", "batches"})
#: Additive optional manifest field (FAR-3471/FAR-3472). The live
#: ``merge-train-state`` manifest (schema_version 1, revision 4) was written
#: before the batch-artefact schema existed and carries only
#: batches/revision/schema_version; an absent ``artefacts`` map normalises to an
#: empty one rather than wedging eligibility and admission. A present value is
#: still validated strictly.
MANIFEST_OPTIONAL_KEYS = frozenset({"artefacts"})
BATCH_KEYS = frozenset(
    {
        "batch_id",
        "status",
        "base_sha",
        "sources",
        "batch_head",
        "validation_attempts",
        "approval",
        "landing_commit",
        "reason",
        "created_revision",
    }
)
#: Additive optional batch fields (FAR-3472/FAR-3473/FAR-3474-FAR-3476). A
#: manifest written before these schemas existed validates without them and
#: they are materialised when their transitions run.
BATCH_OPTIONAL_KEYS = frozenset({"authority_transfer", "late_events", "delivery", "delivery_deferral", "repair_commit", "repair_proof", "reviewer_decision", "repair_validation", "isolation"})
ISOLATION_ATTEMPT_OUTCOMES = frozenset({"passed", "failed", "indeterminate"})
ISOLATION_CLASSIFICATIONS = frozenset({"isolated_broken", "interaction", "budget_exhausted", "inconclusive"})
ISOLATION_MEMBER_OUTCOMES = frozenset({"broken", "healthy", "interaction", "unresolved"})
ISOLATION_PARKED_OUTCOMES = frozenset({"broken", "interaction", "unresolved"})
ISOLATION_KEYS = frozenset(
    {
        "session_id",
        "base_sha",
        "batch_head",
        "composition_fingerprint",
        "failing_files",
        "attempts",
        "classification",
        "member_outcomes",
        "reason",
    }
)
ISOLATION_ATTEMPT_KEYS = frozenset({"attempt_key", "subset", "outcome", "tests", "detail"})
MAX_ISOLATION_FILES = 64
MAX_ISOLATION_ATTEMPTS = 256
REPAIR_PROOF_KEYS = frozenset(
    {
        "batch_id",
        "composition_fingerprint",
        "base_sha",
        "candidate_sha",
        "repair_commit",
        "repaired_head",
        "patch_sha256",
        "files",
        "published_by",
        "applied_at",
    }
)
REVIEWER_DECISION_KEYS = frozenset(
    {
        "batch_head",
        "repair_commit",
        "composition_fingerprint",
        "candidate_sha",
        "reviewer",
        "decision",
        "source_prs",
        "combined_diff_sha256",
        "decided_at",
    }
)
REPAIR_VALIDATION_KEYS = frozenset(
    {
        "batch_head",
        "repair_commit",
        "composition_fingerprint",
        "head_sha",
        "run_id",
        "run_url",
        "outcome",
        "failed_jobs",
        "completed_at",
    }
)
AUTHORITY_TRANSFER_KEYS = frozenset({"batch_head", "transferred_at", "sources"})
TRANSFER_SOURCE_KEYS = frozenset({"number", "head_sha"})
LATE_EVENT_KEYS = frozenset({"kind", "source", "detail", "observed_at"})
LATE_EVENT_KINDS = frozenset({"review", "closure", "freeze", "source_change"})
SOURCE_KEYS = frozenset({"number", "head_sha", "squash_commit", "state"})
ATTEMPT_KEYS = frozenset({"attempt_key", "head_sha", "outcome"})
APPROVAL_KEYS = frozenset({"batch_head", "approver"})
ARTEFACT_KEYS = frozenset({"number", "head_sha", "batch_id", "status", "reason"})

#: Durable post-landing delivery manifest (FAR-3473). The record binds the
#: validated batch revisions (reviewed + squash commits, validation run and
#: landing commit) to the source PRs they delivered, independent of the
#: temporary batch PR. A partially landed batch records only its landed
#: sources; released sources are never part of a delivery manifest.
DELIVERY_DELIVERED = "delivered"
DELIVERY_NEWER_WORK_PRESERVED = "newer-work-preserved"
#: A full or partial landing can record delivery (a partial only for its
#: landed sources; released sources are never recorded as delivered).
DELIVERY_BATCH_STATUSES = frozenset({BATCH_LANDED, BATCH_PARTIALLY_LANDED})
DELIVERY_SOURCE_STATUSES = frozenset({DELIVERY_DELIVERED, DELIVERY_NEWER_WORK_PRESERVED})
DELIVERY_KEYS = frozenset(
    {
        "batch_pr_number",
        "source_prs",
        "reviewed_commits",
        "squash_commits",
        "validation_run",
        "landing_commit",
        "reconciled_at",
        "changelog_labels",
        "github_issue_references",
        "linear_ticket_ids",
    }
)
DELIVERY_SOURCE_KEYS = frozenset(
    {
        "number",
        "reviewed_commit",
        "squash_commit",
        "delivered_revision",
        "status",
    }
)
#: Explicit deferral for a landed base record that cannot be reconciled without
#: fabricating delivery evidence (FAR-3473 rollout compatibility). A pre-manifest
#: batch from before the batch-artefact schema has no recorded batch PR number;
#: marking it deferred keeps every merge-train tick moving without inventing a
#: PR number or a delivery manifest.
LEGACY_UNRECONCILABLE = "legacy_unreconcilable"
DELIVERY_DEFERRAL_STATUSES = frozenset({LEGACY_UNRECONCILABLE})
DELIVERY_DEFERRAL_KEYS = frozenset({"status", "reason", "recorded_at"})
DELIVERY_CHANGELOG_LABEL_RE = re.compile(r"^changelog: [a-z][a-z -]*$")
DELIVERY_LINEAR_ID_RE = re.compile(r"^FAR-\d+$")
MAX_VALIDATION_RUN_LENGTH = 256
MAX_DELIVERY_LABEL_LENGTH = 64
MAX_DELIVERY_LABELS = 64
MAX_DELIVERY_REFERENCES = 256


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


def _require_exact_keys(
    obj: Mapping[str, object],
    expected: frozenset[str],
    field: str,
    *,
    optional: frozenset[str] = frozenset(),
) -> None:
    actual = set(obj.keys())
    allowed = expected | optional
    if not expected <= actual or not actual <= allowed:
        missing = sorted(expected - actual)
        extra = sorted(actual - allowed)
        parts: list[str] = []
        if missing:
            parts.append(f"missing {missing}")
        if extra:
            parts.append(f"unknown {extra}")
        raise ManifestInvalidError(f"{field} has invalid keys ({'; '.join(parts)})")


def _parse_iso_timestamp(value: object, field: str) -> datetime:
    text = _require_str(value, field, max_length=MAX_TIMESTAMP_LENGTH)
    normalised = f"{text[:-1]}+00:00" if text.endswith("Z") else text
    try:
        parsed = datetime.fromisoformat(normalised)
    except ValueError as exc:
        raise ManifestInvalidError(f"{field} is not an ISO-8601 timestamp: {value!r}") from exc
    if parsed.tzinfo is None:
        raise ManifestInvalidError(f"{field} must include a timezone offset")
    return parsed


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


def batch_branch_name(batch_id: str) -> str:
    """Return the deterministic temporary branch name for a reserved batch.

    The branch lives in the reserved ``merge-train-`` namespace and embeds the
    batch id, so a batch's branch and its durable manifest entry can be matched
    mechanically rather than trusting an editable PR label.
    """
    _validate_batch_id(batch_id)
    branch = batch_id if batch_id.startswith(BATCH_BRANCH_PREFIX) else f"{BATCH_BRANCH_PREFIX}{batch_id}"
    if branch == STATE_BRANCH_NAME:
        raise BatchStateError(f"batch id {batch_id!r} maps onto the reserved state branch {STATE_BRANCH_NAME!r}")
    if not _BRANCH_RE.match(branch) or ".." in branch or branch.startswith("-"):
        raise BatchStateError(f"batch id {batch_id!r} does not yield a valid batch branch name {branch!r}")
    return branch


def is_batch_branch_name(branch_ref: object) -> bool:
    """True when ``branch_ref`` is a valid reserved batch branch name."""
    if not isinstance(branch_ref, str):
        return False
    if not branch_ref.startswith(BATCH_BRANCH_PREFIX) or branch_ref == STATE_BRANCH_NAME:
        return False
    suffix = branch_ref[len(BATCH_BRANCH_PREFIX) :]
    if not suffix:
        return False
    try:
        return batch_branch_name(suffix) == branch_ref
    except BatchStateError:
        return False


def reserved_batch_identity_problem(
    *,
    author_login: object,
    head_ref: object,
    base_ref: object = "main",
) -> str | None:
    """Return why a machine-controlled PR identity is NOT a reserved batch PR.

    ``None`` means the PR carries the unforgeable machine identity (the GitHub
    Actions bot login) on a reserved batch branch targeting ``main``. An
    editable label can never satisfy this check on its own.
    """
    if not isinstance(author_login, str) or author_login != BATCH_PR_AUTHOR_LOGIN:
        return f"PR author {author_login!r} is not the machine identity {BATCH_PR_AUTHOR_LOGIN!r}"
    if not isinstance(base_ref, str) or base_ref != "main":
        return f"batch PR base ref is {base_ref!r}, not 'main'"
    if not is_batch_branch_name(head_ref):
        return f"batch PR head ref {head_ref!r} is not a reserved batch branch name"
    return None


def batch_artefact_problem(
    manifest: Mapping[str, Any],
    *,
    number: object,
    head_sha: object,
    head_ref: object,
    author_login: object,
    base_ref: object = "main",
) -> str | None:
    """Return why a PR is NOT a verified reserved batch PR, or None when it is.

    Verification requires ALL of: the machine-controlled author identity, the
    reserved branch namespace on ``main``, and a durable manifest artefact whose
    recorded ``batch_id``, derived branch name and recorded head SHA match this
    exact PR revision. Partial or inconsistent state fails closed.
    """
    state = validate_manifest(dict(manifest))
    identity_problem = reserved_batch_identity_problem(author_login=author_login, head_ref=head_ref, base_ref=base_ref)
    if identity_problem is not None:
        return identity_problem
    try:
        pr_number = _validate_pr_number(number, "number")
    except ManifestInvalidError as exc:
        return str(exc)
    try:
        sha = _require_sha(head_sha, "head_sha")
    except ManifestInvalidError as exc:
        return str(exc)
    if not isinstance(head_ref, str):
        return f"batch PR head ref {head_ref!r} is not a reserved batch branch name"
    artefact = state["artefacts"].get(str(pr_number))
    if artefact is None:
        return f"PR #{pr_number} is not recorded in the durable batch manifest"
    batch_id = artefact["batch_id"]
    if batch_id is None:
        return f"batch artefact PR #{pr_number} carries no batch_id in the durable manifest"
    expected_branch = batch_branch_name(batch_id)
    if head_ref != expected_branch:
        return f"batch PR head ref {head_ref!r} does not match batch {batch_id!r} branch {expected_branch!r}"
    if artefact["head_sha"] is None or artefact["head_sha"] != sha:
        return f"batch PR head {sha} does not match the durable manifest head {artefact['head_sha']!r}"
    return None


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


def _validate_authority_transfer(
    value: object,
    field: str,
    *,
    batch_head: str | None,
    batch_sources: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    transfer = _require_dict(value, field)
    _require_exact_keys(transfer, AUTHORITY_TRANSFER_KEYS, field)
    transfer_head = _require_sha(transfer["batch_head"], f"{field}.batch_head")
    if batch_head is None or transfer_head != batch_head:
        raise ManifestInvalidError(f"{field}.batch_head must bind the exact recorded batch_head")
    _parse_iso_timestamp(transfer["transferred_at"], f"{field}.transferred_at")
    sources_raw = transfer["sources"]
    if not isinstance(sources_raw, list) or not 1 <= len(sources_raw) <= MAX_SOURCES:
        raise ManifestInvalidError(f"{field}.sources must contain between 1 and {MAX_SOURCES} source snapshots")
    snapshots: list[dict[str, Any]] = []
    for index, item in enumerate(sources_raw):
        item_field = f"{field}.sources[{index}]"
        source = _require_dict(item, item_field)
        _require_exact_keys(source, TRANSFER_SOURCE_KEYS, item_field)
        snapshots.append(
            {
                "number": _validate_pr_number(source["number"], f"{item_field}.number"),
                "head_sha": _require_sha(source["head_sha"], f"{item_field}.head_sha"),
            }
        )
    expected = [{"number": source["number"], "head_sha": source["head_sha"]} for source in _included_sources_from(batch_sources)]
    if snapshots != expected:
        raise ManifestInvalidError(f"{field}.sources must match the included batch source revisions in order")
    return {"batch_head": transfer_head, "transferred_at": transfer["transferred_at"], "sources": snapshots}


def _validate_late_event(value: object, field: str) -> dict[str, str]:
    event = _require_dict(value, field)
    _require_exact_keys(event, LATE_EVENT_KEYS, field)
    kind = event["kind"]
    if not isinstance(kind, str) or kind not in LATE_EVENT_KINDS:
        raise ManifestInvalidError(f"{field}.kind is not a recognised late-event kind: {kind!r}")
    source = _require_str(event["source"], f"{field}.source", max_length=MAX_EVENT_FIELD_LENGTH)
    detail = _require_str(event["detail"], f"{field}.detail", max_length=MAX_EVENT_FIELD_LENGTH)
    observed_at = _require_str(event["observed_at"], f"{field}.observed_at", max_length=MAX_TIMESTAMP_LENGTH)
    _parse_iso_timestamp(observed_at, f"{field}.observed_at")
    return {"kind": kind, "source": source, "detail": detail, "observed_at": observed_at}


def _validate_delivery_source_pr(
    item: object,
    item_field: str,
    expected: Mapping[str, Any],
) -> dict[str, Any]:
    source_pr = _require_dict(item, item_field)
    _require_exact_keys(source_pr, DELIVERY_SOURCE_KEYS, item_field)
    number = _validate_pr_number(source_pr["number"], f"{item_field}.number")
    reviewed = _require_sha(source_pr["reviewed_commit"], f"{item_field}.reviewed_commit")
    delivered = _require_sha(source_pr["delivered_revision"], f"{item_field}.delivered_revision")
    squash = _optional_sha(source_pr["squash_commit"], f"{item_field}.squash_commit")
    source_status = source_pr["status"]
    if not isinstance(source_status, str) or source_status not in DELIVERY_SOURCE_STATUSES:
        raise ManifestInvalidError(f"{item_field}.status is not a recognised delivery source status: {source_status!r}")
    if number != expected["number"]:
        raise ManifestInvalidError(f"{item_field}.number {number} does not match batch source #{expected['number']}")
    if reviewed != expected["head_sha"] or delivered != expected["head_sha"]:
        raise ManifestInvalidError(f"{item_field} must bind the reviewed and delivered revision {expected['head_sha']}")
    if squash != expected["squash_commit"]:
        raise ManifestInvalidError(f"{item_field}.squash_commit does not match the batch source squash commit")
    return {
        "number": number,
        "reviewed_commit": reviewed,
        "squash_commit": squash,
        "delivered_revision": delivered,
        "status": source_status,
    }


def _validate_delivery_commit_lists(
    delivery: Mapping[str, Any],
    field: str,
    sources: Sequence[Mapping[str, Any]],
) -> tuple[list[str], list[str | None]]:
    reviewed_raw = delivery["reviewed_commits"]
    expected_reviewed = [source["head_sha"] for source in sources]
    if not isinstance(reviewed_raw, list) or [_require_sha(item, f"{field}.reviewed_commits[{index}]") for index, item in enumerate(reviewed_raw)] != expected_reviewed:
        raise ManifestInvalidError(f"{field}.reviewed_commits must match the batch source revisions in order")
    squash_raw = delivery["squash_commits"]
    expected_squash = [source["squash_commit"] for source in sources]
    if not isinstance(squash_raw, list) or [_optional_sha(item, f"{field}.squash_commits[{index}]") for index, item in enumerate(squash_raw)] != expected_squash:
        raise ManifestInvalidError(f"{field}.squash_commits must match the batch source squash commits in order")
    return expected_reviewed, expected_squash


def _validate_delivery_labels(delivery: Mapping[str, Any], field: str) -> list[str]:
    labels_raw = delivery["changelog_labels"]
    if not isinstance(labels_raw, list) or len(labels_raw) > MAX_DELIVERY_LABELS:
        raise ManifestInvalidError(f"{field}.changelog_labels must be a list of at most {MAX_DELIVERY_LABELS} labels")
    labels: list[str] = []
    for index, item in enumerate(labels_raw):
        label = _require_str(item, f"{field}.changelog_labels[{index}]", max_length=MAX_DELIVERY_LABEL_LENGTH)
        if DELIVERY_CHANGELOG_LABEL_RE.fullmatch(label) is None:
            raise ManifestInvalidError(f"{field}.changelog_labels[{index}] must be a changelog:* label")
        labels.append(label)
    if len(set(labels)) != len(labels):
        raise ManifestInvalidError(f"{field}.changelog_labels contains duplicate labels")
    return labels


def _validate_delivery_issue_refs(delivery: Mapping[str, Any], field: str) -> list[int]:
    issues_raw = delivery["github_issue_references"]
    if not isinstance(issues_raw, list) or len(issues_raw) > MAX_DELIVERY_REFERENCES:
        raise ManifestInvalidError(f"{field}.github_issue_references must be a list of at most {MAX_DELIVERY_REFERENCES} issue numbers")
    issues = [_validate_pr_number(item, f"{field}.github_issue_references[{index}]") for index, item in enumerate(issues_raw)]
    if len(set(issues)) != len(issues):
        raise ManifestInvalidError(f"{field}.github_issue_references contains duplicate issue numbers")
    return issues


def _validate_delivery_linear_ids(delivery: Mapping[str, Any], field: str) -> list[str]:
    linear_raw = delivery["linear_ticket_ids"]
    if not isinstance(linear_raw, list) or len(linear_raw) > MAX_DELIVERY_REFERENCES:
        raise ManifestInvalidError(f"{field}.linear_ticket_ids must be a list of at most {MAX_DELIVERY_REFERENCES} ticket ids")
    linear_ids: list[str] = []
    for index, item in enumerate(linear_raw):
        identifier = _require_str(item, f"{field}.linear_ticket_ids[{index}]", max_length=64)
        if DELIVERY_LINEAR_ID_RE.fullmatch(identifier) is None:
            raise ManifestInvalidError(f"{field}.linear_ticket_ids[{index}] must be a FAR-<number> ticket id")
        linear_ids.append(identifier)
    if len(set(linear_ids)) != len(linear_ids):
        raise ManifestInvalidError(f"{field}.linear_ticket_ids contains duplicate ticket ids")
    return linear_ids


def _validate_delivery(
    value: object,
    field: str,
    *,
    status: str,
    landing_commit: str | None,
    sources: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    delivery = _require_dict(value, field)
    _require_exact_keys(delivery, DELIVERY_KEYS, field)
    if status not in DELIVERY_BATCH_STATUSES or landing_commit is None:
        raise ManifestInvalidError(f"{field} is only valid on a landed or partially landed batch with a landing_commit")
    # A delivery manifest records ONLY the sources that actually landed. A
    # build-excluded source (released) and any released source of a partial
    # landing were not delivered and must never appear in the manifest.
    expected_sources = [source for source in sources if source.get("state") == SOURCE_LANDED]
    if not expected_sources:
        raise ManifestInvalidError(f"{field} cannot record delivery for a batch with no landed sources")
    batch_pr_number = _validate_pr_number(delivery["batch_pr_number"], f"{field}.batch_pr_number")
    source_prs_raw = delivery["source_prs"]
    if not isinstance(source_prs_raw, list) or len(source_prs_raw) != len(expected_sources):
        raise ManifestInvalidError(f"{field}.source_prs must list the batch's {len(expected_sources)} landed source PR(s)")
    source_prs = [_validate_delivery_source_pr(item, f"{field}.source_prs[{index}]", expected_sources[index]) for index, item in enumerate(source_prs_raw)]
    expected_reviewed, expected_squash = _validate_delivery_commit_lists(delivery, field, expected_sources)
    validation_run = _require_str(delivery["validation_run"], f"{field}.validation_run", max_length=MAX_VALIDATION_RUN_LENGTH)
    delivery_landing = _require_sha(delivery["landing_commit"], f"{field}.landing_commit")
    if delivery_landing != landing_commit:
        raise ManifestInvalidError(f"{field}.landing_commit does not match the batch landing_commit")
    _parse_iso_timestamp(delivery["reconciled_at"], f"{field}.reconciled_at")
    return {
        "batch_pr_number": batch_pr_number,
        "source_prs": source_prs,
        "reviewed_commits": list(expected_reviewed),
        "squash_commits": list(expected_squash),
        "validation_run": validation_run,
        "landing_commit": delivery_landing,
        "reconciled_at": delivery["reconciled_at"],
        "changelog_labels": _validate_delivery_labels(delivery, field),
        "github_issue_references": _validate_delivery_issue_refs(delivery, field),
        "linear_ticket_ids": _validate_delivery_linear_ids(delivery, field),
    }


def _validate_delivery_deferral(
    value: object,
    field: str,
    *,
    status: str,
    landing_commit: str | None,
) -> dict[str, Any]:
    deferral = _require_dict(value, field)
    _require_exact_keys(deferral, DELIVERY_DEFERRAL_KEYS, field)
    if status not in DELIVERY_BATCH_STATUSES or landing_commit is None:
        raise ManifestInvalidError(f"{field} is only valid on a landed or partially landed batch with a landing_commit")
    deferral_status = deferral["status"]
    if not isinstance(deferral_status, str) or deferral_status not in DELIVERY_DEFERRAL_STATUSES:
        raise ManifestInvalidError(f"{field}.status is not a recognised delivery deferral status: {deferral_status!r}")
    reason = _require_str(deferral["reason"], f"{field}.reason", max_length=MAX_REASON_LENGTH)
    recorded_at = _require_str(deferral["recorded_at"], f"{field}.recorded_at", max_length=MAX_TIMESTAMP_LENGTH)
    _parse_iso_timestamp(recorded_at, f"{field}.recorded_at")
    return {"status": deferral_status, "reason": reason, "recorded_at": recorded_at}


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


def _included_source(source: Mapping[str, Any]) -> bool:
    """True when a source belongs to the batch composition.

    A source excluded by the build (released before any squash commit was
    recorded) is outside the composition. A source released by a partial
    landing keeps its recorded squash commit and remains part of the original
    composition for historical evidence (authority transfer, reviewer decision).
    """
    return source["state"] != SOURCE_RELEASED or source.get("squash_commit") is not None


def included_sources(batch: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Sources composing the batch (build-excluded released sources omitted)."""
    return [dict(source) for source in batch["sources"] if _included_source(source)]


def included_source_numbers(batch: Mapping[str, Any]) -> list[int]:
    """Ordered PR numbers of the sources composing the batch."""
    return [int(source["number"]) for source in batch["sources"] if _included_source(source)]


def _included_sources_from(sources: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    return [source for source in sources if _included_source(source)]


def _require_landed_batch(field: str, source_states: set[str], landing_commit: str | None) -> None:
    if landing_commit is None:
        raise ManifestInvalidError(f"{field}: a landed batch must record landing_commit")
    if SOURCE_LANDED not in source_states or not source_states <= {SOURCE_LANDED, SOURCE_RELEASED}:
        raise ManifestInvalidError(f"{field}: a landed batch must hold at least one landed source and only landed or released sources")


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
    source_states: set[str],
    landing_commit: str | None,
) -> None:
    if landing_commit is not None:
        raise ManifestInvalidError(f"{field}: an unresolved batch must not carry a landing_commit")
    if not source_states <= (SOURCE_UNRESOLVED_STATES | {SOURCE_RELEASED}):
        raise ManifestInvalidError(f"{field}: an unresolved batch cannot hold landed sources or unknown states")
    if not source_states & SOURCE_UNRESOLVED_STATES:
        raise ManifestInvalidError(f"{field}: an unresolved batch must retain at least one unresolved included source")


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
    elif status == BATCH_PARTITIONED:
        if landing_commit is not None:
            raise ManifestInvalidError(f"{field}: a partitioned batch must not carry a landing_commit")
        if source_states != {SOURCE_RELEASED, SOURCE_PARKED}:
            raise ManifestInvalidError(f"{field}: a partitioned batch must hold both parked and released source states")
    elif status == BATCH_PARKED:
        _require_unresolved_batch(field, source_states, landing_commit)
        if SOURCE_PARKED not in source_states or not source_states <= {SOURCE_PARKED, SOURCE_RELEASED}:
            raise ManifestInvalidError(f"{field}: a parked batch must hold at least one parked source and only parked or build-excluded released sources")
    else:
        _require_unresolved_batch(field, source_states, landing_commit)
        if status == BATCH_ACTIVE and SOURCE_PARKED in source_states:
            raise ManifestInvalidError(f"{field}: an active batch cannot hold parked sources")


def normalise_review_decision(value: object) -> str:
    """Canonicalise a reviewer decision to ``approved`` or ``rejected``."""
    if not isinstance(value, str) or not value.strip():
        raise ManifestInvalidError("reviewer decision must be a non-empty string")
    token = re.sub(r"[^a-z0-9]+", "_", value.strip().lower()).strip("_")
    if token in {"approved", "approve", "accept", "accepted"}:
        return "approved"
    if token in {"rejected", "reject", "deny", "denied", "changes_requested", "request_changes", "requested_changes"}:
        return "rejected"
    raise ManifestInvalidError(f"unrecognised reviewer decision {value!r}")


def normalise_validation_outcome(value: object) -> str:
    """Canonicalise a validation run outcome to ``success`` or ``failure``."""
    if not isinstance(value, str) or not value.strip():
        raise ManifestInvalidError("validation run outcome must be a non-empty string")
    token = re.sub(r"[^a-z0-9]+", "_", value.strip().lower()).strip("_")
    if token in {"success", "succeeded", "passed", "pass", "green"}:
        return "success"
    if token in {"failure", "failed", "fail", "error", "cancelled", "canceled", "timed_out", "timedout"}:
        return "failure"
    raise ManifestInvalidError(f"unrecognised validation run outcome {value!r}")


def _validate_repair_proof(value: object, field: str) -> dict[str, Any]:
    proof = _require_dict(value, field)
    _require_exact_keys(proof, REPAIR_PROOF_KEYS, field)
    batch_id = _validate_batch_id(proof["batch_id"], f"{field}.batch_id")
    composition = proof["composition_fingerprint"]
    if not isinstance(composition, str) or not re.fullmatch(_SHA256_PATTERN, composition):
        raise ManifestInvalidError(f"{field}.composition_fingerprint must be a 64-character SHA-256 fingerprint")
    base_sha = _require_sha(proof["base_sha"], f"{field}.base_sha")
    candidate_sha = _require_sha(proof["candidate_sha"], f"{field}.candidate_sha")
    repair_commit = _require_sha(proof["repair_commit"], f"{field}.repair_commit")
    repaired_head = _require_sha(proof["repaired_head"], f"{field}.repaired_head")
    if candidate_sha == repaired_head:
        raise ManifestInvalidError(f"{field}: a repair proof must bind a new repaired head, not the candidate head")
    patch_sha256 = proof["patch_sha256"]
    if not isinstance(patch_sha256, str) or not re.fullmatch(_SHA256_PATTERN, patch_sha256):
        raise ManifestInvalidError(f"{field}.patch_sha256 must be a 64-character SHA-256 digest")
    files = proof["files"]
    if not isinstance(files, list) or not files or any(not isinstance(name, str) or not name for name in files) or len(set(files)) != len(files):
        raise ManifestInvalidError(f"{field}.files must be a non-empty list of unique repo-relative paths")
    for name in files:
        normalised = name.replace("\\\\", "/")
        if normalised.startswith("/") or ".." in normalised.split("/"):
            raise ManifestInvalidError(f"{field}.files contains a non-repo-relative path: {name!r}")
    published_by = _require_str(proof["published_by"], f"{field}.published_by", max_length=MAX_APPROVER_LENGTH)
    applied_at = _require_str(proof["applied_at"], f"{field}.applied_at", max_length=MAX_TIMESTAMP_LENGTH)
    _parse_iso_timestamp(applied_at, f"{field}.applied_at")
    return {
        "batch_id": batch_id,
        "composition_fingerprint": composition,
        "base_sha": base_sha,
        "candidate_sha": candidate_sha,
        "repair_commit": repair_commit,
        "repaired_head": repaired_head,
        "patch_sha256": patch_sha256,
        "files": list(files),
        "published_by": published_by,
        "applied_at": applied_at,
    }


def _validate_reviewer_decision(value: object, field: str) -> dict[str, Any]:
    decision_raw = _require_dict(value, field)
    _require_exact_keys(decision_raw, REVIEWER_DECISION_KEYS, field)
    batch_head = _require_sha(decision_raw["batch_head"], f"{field}.batch_head")
    repair_commit = _require_sha(decision_raw["repair_commit"], f"{field}.repair_commit")
    composition = decision_raw["composition_fingerprint"]
    if not isinstance(composition, str) or not re.fullmatch(_SHA256_PATTERN, composition):
        raise ManifestInvalidError(f"{field}.composition_fingerprint must be a 64-character SHA-256 fingerprint")
    candidate_sha = _require_sha(decision_raw["candidate_sha"], f"{field}.candidate_sha")
    reviewer = _require_str(decision_raw["reviewer"], f"{field}.reviewer", max_length=MAX_APPROVER_LENGTH)
    decision = normalise_review_decision(decision_raw["decision"])
    source_prs_raw = decision_raw["source_prs"]
    if not isinstance(source_prs_raw, list) or not source_prs_raw:
        raise ManifestInvalidError(f"{field}.source_prs must list the original PR numbers the reviewer judged")
    source_prs = [_validate_pr_number(number, f"{field}.source_prs[{index}]") for index, number in enumerate(source_prs_raw)]
    if len(set(source_prs)) != len(source_prs):
        raise ManifestInvalidError(f"{field}.source_prs contains duplicate PR numbers")
    combined_diff_sha256 = decision_raw["combined_diff_sha256"]
    if not isinstance(combined_diff_sha256, str) or not re.fullmatch(_SHA256_PATTERN, combined_diff_sha256):
        raise ManifestInvalidError(f"{field}.combined_diff_sha256 must be a 64-character SHA-256 digest")
    decided_at = _require_str(decision_raw["decided_at"], f"{field}.decided_at", max_length=MAX_TIMESTAMP_LENGTH)
    _parse_iso_timestamp(decided_at, f"{field}.decided_at")
    return {
        "batch_head": batch_head,
        "repair_commit": repair_commit,
        "composition_fingerprint": composition,
        "candidate_sha": candidate_sha,
        "reviewer": reviewer,
        "decision": decision,
        "source_prs": source_prs,
        "combined_diff_sha256": combined_diff_sha256,
        "decided_at": decided_at,
    }


def _validate_repair_validation(value: object, field: str) -> dict[str, Any]:
    validation_raw = _require_dict(value, field)
    _require_exact_keys(validation_raw, REPAIR_VALIDATION_KEYS, field)
    batch_head = _require_sha(validation_raw["batch_head"], f"{field}.batch_head")
    repair_commit = _require_sha(validation_raw["repair_commit"], f"{field}.repair_commit")
    composition = validation_raw["composition_fingerprint"]
    if not isinstance(composition, str) or not re.fullmatch(_SHA256_PATTERN, composition):
        raise ManifestInvalidError(f"{field}.composition_fingerprint must be a 64-character SHA-256 fingerprint")
    head_sha = _require_sha(validation_raw["head_sha"], f"{field}.head_sha")
    run_id_raw = validation_raw["run_id"]
    if isinstance(run_id_raw, bool) or not isinstance(run_id_raw, (str, int)):
        raise ManifestInvalidError(f"{field}.run_id must be a non-empty string or integer")
    run_id = str(run_id_raw)
    if not run_id:
        raise ManifestInvalidError(f"{field}.run_id must be a non-empty string or integer")
    run_url = _require_str(validation_raw["run_url"], f"{field}.run_url", max_length=MAX_EVENT_FIELD_LENGTH)
    outcome = normalise_validation_outcome(validation_raw["outcome"])
    failed_jobs_raw = validation_raw["failed_jobs"]
    if not isinstance(failed_jobs_raw, list) or any(not isinstance(job, str) or not job for job in failed_jobs_raw):
        raise ManifestInvalidError(f"{field}.failed_jobs must be a list of job names")
    completed_at = _require_str(validation_raw["completed_at"], f"{field}.completed_at", max_length=MAX_TIMESTAMP_LENGTH)
    _parse_iso_timestamp(completed_at, f"{field}.completed_at")
    return {
        "batch_head": batch_head,
        "repair_commit": repair_commit,
        "composition_fingerprint": composition,
        "head_sha": head_sha,
        "run_id": run_id,
        "run_url": run_url,
        "outcome": outcome,
        "failed_jobs": list(failed_jobs_raw),
        "completed_at": completed_at,
    }


def _validate_isolation_attempt(value: object, field: str) -> dict[str, Any]:
    attempt = _require_dict(value, field)
    _require_exact_keys(attempt, ISOLATION_ATTEMPT_KEYS, field)
    attempt_key = _require_str(attempt["attempt_key"], f"{field}.attempt_key", max_length=MAX_ATTEMPT_KEY_LENGTH)
    subset_raw = attempt["subset"]
    if not isinstance(subset_raw, list) or not subset_raw or len(subset_raw) > MAX_SOURCES:
        raise ManifestInvalidError(f"{field}.subset must list 1..{MAX_SOURCES} PR numbers")
    subset = [_validate_pr_number(item, f"{field}.subset[{index}]") for index, item in enumerate(subset_raw)]
    if len(set(subset)) != len(subset):
        raise ManifestInvalidError(f"{field}.subset contains duplicate PR numbers")
    outcome = attempt["outcome"]
    if not isinstance(outcome, str) or outcome not in ISOLATION_ATTEMPT_OUTCOMES:
        raise ManifestInvalidError(f"{field}.outcome is not a recognised isolation outcome: {outcome!r}")
    tests_raw = attempt["tests"]
    if not isinstance(tests_raw, list) or len(tests_raw) > MAX_ISOLATION_FILES or any(not isinstance(name, str) or not name for name in tests_raw):
        raise ManifestInvalidError(f"{field}.tests must be a bounded list of targeted test names")
    detail = _require_str(attempt["detail"], f"{field}.detail", max_length=MAX_REASON_LENGTH, allow_empty=True)
    return {"attempt_key": attempt_key, "subset": subset, "outcome": outcome, "tests": list(tests_raw), "detail": detail}


def _validate_isolation_header(
    isolation: Mapping[str, Any],
    field: str,
    *,
    base_sha: str,
    batch_head: str | None,
) -> tuple[str, str, str, str]:
    session_id = _require_str(isolation["session_id"], f"{field}.session_id", max_length=MAX_BATCH_ID_LENGTH)
    if not _BATCH_ID_RE.match(session_id):
        raise ManifestInvalidError(f"{field}.session_id must match {_BATCH_ID_RE.pattern}")
    recorded_base = _require_sha(isolation["base_sha"], f"{field}.base_sha")
    if recorded_base != base_sha:
        raise ManifestInvalidError(f"{field}.base_sha must match the recorded batch base_sha")
    recorded_head = _require_sha(isolation["batch_head"], f"{field}.batch_head")
    if batch_head is None or recorded_head != batch_head:
        raise ManifestInvalidError(f"{field}.batch_head must bind the exact recorded batch_head")
    composition = isolation["composition_fingerprint"]
    if not isinstance(composition, str) or not re.fullmatch(_SHA256_PATTERN, composition):
        raise ManifestInvalidError(f"{field}.composition_fingerprint must be a 64-character SHA-256 fingerprint")
    return session_id, recorded_base, recorded_head, str(composition)


def _validate_isolation_files(files_raw: object, field: str) -> list[str]:
    if not isinstance(files_raw, list) or not files_raw or len(files_raw) > MAX_ISOLATION_FILES:
        raise ManifestInvalidError(f"{field}.failing_files must list 1..{MAX_ISOLATION_FILES} failing test files")
    files: list[str] = []
    for index, name in enumerate(files_raw):
        text = _require_str(name, f"{field}.failing_files[{index}]", max_length=MAX_EVENT_FIELD_LENGTH)
        if text.startswith("/") or ".." in text.replace("\\", "/").split("/"):
            raise ManifestInvalidError(f"{field}.failing_files[{index}] is not repo-relative")
        files.append(text)
    if len(set(files)) != len(files):
        raise ManifestInvalidError(f"{field}.failing_files contains duplicate entries")
    return files


def _validate_isolation_attempts(attempts_raw: object, field: str) -> list[dict[str, Any]]:
    if not isinstance(attempts_raw, list) or len(attempts_raw) > MAX_ISOLATION_ATTEMPTS:
        raise ManifestInvalidError(f"{field}.attempts must be a list of at most {MAX_ISOLATION_ATTEMPTS} split attempts")
    attempts = [_validate_isolation_attempt(item, f"{field}.attempts[{index}]") for index, item in enumerate(attempts_raw)]
    attempt_keys = [attempt["attempt_key"] for attempt in attempts]
    if len(set(attempt_keys)) != len(attempt_keys):
        raise ManifestInvalidError(f"{field}.attempts contains duplicate attempt keys")
    return attempts


def _validate_isolation_classification(classification: object, field: str) -> str:
    if not isinstance(classification, str) or classification not in ISOLATION_CLASSIFICATIONS:
        raise ManifestInvalidError(f"{field}.classification is not a recognised isolation classification: {classification!r}")
    return classification


def _validate_isolation_member_outcomes(
    outcomes_raw: object,
    field: str,
    *,
    sources: Sequence[Mapping[str, Any]],
) -> dict[str, str]:
    outcomes = _require_dict(outcomes_raw, f"{field}.member_outcomes")
    expected_keys = {str(source["number"]) for source in sources}
    unknown = sorted(set(outcomes.keys()) - expected_keys)
    if unknown:
        raise ManifestInvalidError(f"{field}.member_outcomes names unknown source PR(s) {unknown}; expected a subset of {sorted(int(key) for key in expected_keys)}")
    member_outcomes: dict[str, str] = {}
    for key, raw_outcome in outcomes.items():
        if not isinstance(key, str) or not key.isdigit() or str(int(key)) != key:
            raise ManifestInvalidError(f"{field}.member_outcomes key {key!r} is not a canonical PR number string")
        if not isinstance(raw_outcome, str) or raw_outcome not in ISOLATION_MEMBER_OUTCOMES:
            raise ManifestInvalidError(f"{field}.member_outcomes[{key!r}] is not a recognised member outcome: {raw_outcome!r}")
        member_outcomes[key] = raw_outcome
    return member_outcomes


def _validate_partitioned_isolation(
    field: str,
    member_outcomes: Mapping[str, str],
    source_states: set[str],
) -> None:
    healthy_members = [key for key, outcome in member_outcomes.items() if outcome == "healthy"]
    parked_members = [key for key, outcome in member_outcomes.items() if outcome in ISOLATION_PARKED_OUTCOMES]
    if not healthy_members or not parked_members:
        raise ManifestInvalidError(f"{field}: a partitioned batch must have both healthy released and parked members")
    if source_states != {SOURCE_RELEASED, SOURCE_PARKED}:
        raise ManifestInvalidError(f"{field}: a partitioned batch must hold released and parked source states")


def _validate_parked_isolation(
    field: str,
    member_outcomes: Mapping[str, str],
    source_states: set[str],
) -> None:
    healthy_members = [key for key, outcome in member_outcomes.items() if outcome == "healthy"]
    parked_members = [key for key, outcome in member_outcomes.items() if outcome in ISOLATION_PARKED_OUTCOMES]
    if healthy_members or not parked_members:
        raise ManifestInvalidError(f"{field}: a parked batch cannot release healthy members")
    if SOURCE_PARKED not in source_states or not source_states <= {SOURCE_PARKED, SOURCE_RELEASED}:
        raise ManifestInvalidError(f"{field}: a parked batch must hold at least one parked source and only parked or build-excluded released sources")


def _validate_isolation_status(
    field: str,
    status: str,
    member_outcomes: Mapping[str, str],
    source_states: set[str],
) -> None:
    if status == BATCH_PARTITIONED:
        _validate_partitioned_isolation(field, member_outcomes, source_states)
    elif status == BATCH_PARKED:
        _validate_parked_isolation(field, member_outcomes, source_states)
    elif status != BATCH_ABORTED:
        raise ManifestInvalidError(f"{field}: isolation may only be recorded on a parked, partitioned or aborted batch")


def _validate_isolation_source_states(
    field: str,
    status: str,
    batch_head: str | None,
    sources: Sequence[Mapping[str, Any]],
    member_outcomes: Mapping[str, str],
) -> None:
    if batch_head is None:
        return
    for source in sources:
        key = str(source["number"])
        if key not in member_outcomes:
            if source["state"] != SOURCE_RELEASED:
                raise ManifestInvalidError(f"{field}.member_outcomes is missing a recorded outcome for unresolved source PR #{source['number']}")
            # A build-excluded released source is outside the isolation composition.
            continue
        outcome = member_outcomes[key]
        expected_state = SOURCE_RELEASED if outcome == "healthy" else SOURCE_PARKED
        if status in {BATCH_PARTITIONED, BATCH_PARKED} and source["state"] != expected_state:
            raise ManifestInvalidError(f"{field}.member_outcomes[{source['number']}] conflicts with source state {source['state']!r}")


def _validate_isolation(
    value: object,
    field: str,
    *,
    base_sha: str,
    batch_head: str | None,
    sources: Sequence[Mapping[str, Any]],
    status: str,
    source_states: set[str],
) -> dict[str, Any]:
    isolation = _require_dict(value, field)
    _require_exact_keys(isolation, ISOLATION_KEYS, field)
    session_id, recorded_base, recorded_head, composition = _validate_isolation_header(
        isolation,
        field,
        base_sha=base_sha,
        batch_head=batch_head,
    )
    files = _validate_isolation_files(isolation["failing_files"], field)
    attempts = _validate_isolation_attempts(isolation["attempts"], field)
    classification = _validate_isolation_classification(isolation["classification"], field)
    member_outcomes = _validate_isolation_member_outcomes(isolation["member_outcomes"], field, sources=sources)
    reason = _require_str(isolation["reason"], f"{field}.reason", max_length=MAX_REASON_LENGTH)
    _validate_isolation_status(field, status, member_outcomes, source_states)
    _validate_isolation_source_states(field, status, batch_head, sources, member_outcomes)
    return {
        "session_id": session_id,
        "base_sha": recorded_base,
        "batch_head": recorded_head,
        "composition_fingerprint": composition,
        "failing_files": files,
        "attempts": attempts,
        "classification": classification,
        "member_outcomes": member_outcomes,
        "reason": reason,
    }


def _validate_batch_core_fields(
    batch: Mapping[str, Any],
    field: str,
    batch_id_key: str,
) -> dict[str, Any]:
    batch_id = _validate_batch_id(batch["batch_id"], f"{field}.batch_id")
    if batch_id != batch_id_key:
        raise ManifestInvalidError(f"{field}.batch_id {batch_id!r} does not match its map key {batch_id_key!r}")
    status = batch["status"]
    if not isinstance(status, str) or status not in BATCH_STATUSES:
        raise ManifestInvalidError(f"{field}.status is not a recognised batch status: {status!r}")
    base_sha = _require_sha(batch["base_sha"], f"{field}.base_sha")
    sources = _validate_batch_sources(batch, field)
    if status in {BATCH_ACTIVE, BATCH_UNCERTAIN, BATCH_PARKED, BATCH_LANDED}:
        for index, source in enumerate(sources):
            if source["state"] == SOURCE_RELEASED and source["squash_commit"] is not None:
                raise ManifestInvalidError(f"{field}.sources[{index}]: a released source in status {status!r} must not carry a squash_commit")
    numbers = [source["number"] for source in sources]
    batch_head = _optional_sha(batch["batch_head"], f"{field}.batch_head")
    attempts = _validate_validation_attempts(batch, field)
    repair_commit = _optional_sha(batch.get("repair_commit"), f"{field}.repair_commit")
    return {
        "batch_id": batch_id,
        "status": status,
        "base_sha": base_sha,
        "sources": sources,
        "numbers": numbers,
        "batch_head": batch_head,
        "attempts": attempts,
        "repair_commit": repair_commit,
    }


def _validate_batch_approval_and_metadata(
    batch: Mapping[str, Any],
    field: str,
    *,
    batch_head: str | None,
) -> dict[str, Any]:
    approval_raw = batch["approval"]
    approval = None if approval_raw is None else _validate_approval(approval_raw, f"{field}.approval")
    landing_commit = _optional_sha(batch["landing_commit"], f"{field}.landing_commit")
    reason = _require_str(batch["reason"], f"{field}.reason", max_length=MAX_REASON_LENGTH, allow_empty=True)
    created_revision = batch["created_revision"]
    if not _is_int(created_revision) or created_revision < 0:
        raise ManifestInvalidError(f"{field}.created_revision must be a non-negative integer")
    if approval is not None and (batch_head is None or approval["batch_head"] != batch_head):
        raise ManifestInvalidError(f"{field}.approval must bind the exact recorded batch_head")
    return {
        "approval": approval,
        "landing_commit": landing_commit,
        "reason": reason,
        "created_revision": created_revision,
    }


def _validate_batch_transfer_and_events(
    batch: Mapping[str, Any],
    field: str,
    *,
    batch_head: str | None,
    sources: list[dict[str, Any]],
) -> tuple[dict[str, Any] | None, list[dict[str, str]]]:
    authority_transfer_raw = batch.get("authority_transfer")
    authority_transfer = (
        None
        if authority_transfer_raw is None
        else _validate_authority_transfer(
            authority_transfer_raw,
            f"{field}.authority_transfer",
            batch_head=batch_head,
            batch_sources=sources,
        )
    )
    late_events_raw = batch.get("late_events", [])
    if not isinstance(late_events_raw, list) or len(late_events_raw) > MAX_LATE_EVENTS:
        raise ManifestInvalidError(f"{field}.late_events must be a list of at most {MAX_LATE_EVENTS} events")
    late_events = [_validate_late_event(item, f"{field}.late_events[{index}]") for index, item in enumerate(late_events_raw)]
    if late_events and authority_transfer is None:
        raise ManifestInvalidError(f"{field}.late_events require a recorded authority_transfer")
    return authority_transfer, late_events


def _validate_batch_repair_proof(
    batch: Mapping[str, Any],
    field: str,
    *,
    batch_id: str,
    base_sha: str,
    batch_head: str | None,
    repair_commit: str | None,
) -> dict[str, Any] | None:
    repair_proof_raw = batch.get("repair_proof")
    repair_proof = None if repair_proof_raw is None else _validate_repair_proof(repair_proof_raw, f"{field}.repair_proof")
    if repair_proof is None:
        return None
    if repair_proof["batch_id"] != batch_id:
        raise ManifestInvalidError(f"{field}.repair_proof must bind batch {batch_id!r}")
    if repair_proof["base_sha"] != base_sha:
        raise ManifestInvalidError(f"{field}.repair_proof must bind the recorded batch base_sha")
    if repair_commit is None:
        raise ManifestInvalidError(f"{field}.repair_proof requires a recorded repair_commit")
    if repair_proof["repair_commit"] != repair_commit:
        raise ManifestInvalidError(f"{field}.repair_proof repair_commit must match the recorded repair_commit")
    if batch_head is None or repair_proof["repaired_head"] != batch_head:
        raise ManifestInvalidError(f"{field}.repair_proof must bind the exact recorded batch_head")
    return repair_proof


def _validate_batch_reviewer_decision(
    batch: Mapping[str, Any],
    field: str,
    *,
    batch_head: str | None,
    repair_commit: str | None,
    repair_proof: Mapping[str, Any] | None,
    numbers: Sequence[int],
) -> dict[str, Any] | None:
    reviewer_decision_raw = batch.get("reviewer_decision")
    reviewer_decision = None if reviewer_decision_raw is None else _validate_reviewer_decision(reviewer_decision_raw, f"{field}.reviewer_decision")
    if reviewer_decision is None:
        return None
    if repair_proof is None:
        raise ManifestInvalidError(f"{field}.reviewer_decision requires a recorded repair_proof")
    if batch_head is None or reviewer_decision["batch_head"] != batch_head:
        raise ManifestInvalidError(f"{field}.reviewer_decision must bind the exact repaired batch_head")
    if reviewer_decision["repair_commit"] != (repair_commit or ""):
        raise ManifestInvalidError(f"{field}.reviewer_decision repair_commit must match the recorded repair_commit")
    if reviewer_decision["candidate_sha"] != repair_proof["candidate_sha"]:
        raise ManifestInvalidError(f"{field}.reviewer_decision candidate_sha must match the pre-repair candidate head")
    if reviewer_decision["composition_fingerprint"] != repair_proof["composition_fingerprint"]:
        raise ManifestInvalidError(f"{field}.reviewer_decision composition_fingerprint must match the repair proof")
    if sorted(reviewer_decision["source_prs"]) != sorted(numbers):
        raise ManifestInvalidError(f"{field}.reviewer_decision source_prs must cover the original batch source PRs")
    if reviewer_decision["reviewer"].lower() == repair_proof["published_by"].lower():
        raise ManifestInvalidError(f"{field}.reviewer_decision reviewer must be independent of the publisher (no self-approval)")
    return reviewer_decision


def _validate_batch_repair_validation(
    batch: Mapping[str, Any],
    field: str,
    *,
    batch_head: str | None,
    repair_commit: str | None,
    repair_proof: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    repair_validation_raw = batch.get("repair_validation")
    repair_validation = None if repair_validation_raw is None else _validate_repair_validation(repair_validation_raw, f"{field}.repair_validation")
    if repair_validation is None:
        return None
    if repair_proof is None:
        raise ManifestInvalidError(f"{field}.repair_validation requires a recorded repair_proof")
    if batch_head is None or repair_validation["batch_head"] != batch_head or repair_validation["head_sha"] != batch_head:
        raise ManifestInvalidError(f"{field}.repair_validation must bind the exact repaired batch_head")
    if repair_validation["repair_commit"] != (repair_commit or ""):
        raise ManifestInvalidError(f"{field}.repair_validation repair_commit must match the recorded repair_commit")
    if repair_validation["composition_fingerprint"] != repair_proof["composition_fingerprint"]:
        raise ManifestInvalidError(f"{field}.repair_validation composition_fingerprint must match the repair proof")
    return repair_validation


def _validate_batch_isolation_record(
    batch: Mapping[str, Any],
    field: str,
    *,
    base_sha: str,
    batch_head: str | None,
    sources: list[dict[str, Any]],
    status: str,
    landing_commit: str | None,
) -> dict[str, Any] | None:
    source_states = {source["state"] for source in sources}
    _validate_batch_status(field, status, source_states, landing_commit)
    isolation_raw = batch.get("isolation")
    isolation = (
        None
        if isolation_raw is None
        else _validate_isolation(
            isolation_raw,
            f"{field}.isolation",
            base_sha=base_sha,
            batch_head=batch_head,
            sources=sources,
            status=status,
            source_states=source_states,
        )
    )
    if status == BATCH_PARTITIONED and isolation is None:
        raise ManifestInvalidError(f"{field}: a partitioned batch requires a recorded isolation result")
    if status in {BATCH_ACTIVE, BATCH_UNCERTAIN, BATCH_LANDED, BATCH_PARTIALLY_LANDED} and isolation is not None:
        raise ManifestInvalidError(f"{field}: isolation cannot be recorded on a batch in status {status!r}")
    return isolation


def _validate_batch(batch_id_key: str, input_value: object) -> dict[str, Any]:
    field = f"batches[{batch_id_key!r}]"
    batch = _require_dict(input_value, field)
    _require_exact_keys(batch, BATCH_KEYS, field, optional=BATCH_OPTIONAL_KEYS)
    core = _validate_batch_core_fields(batch, field, batch_id_key)
    metadata = _validate_batch_approval_and_metadata(batch, field, batch_head=core["batch_head"])
    authority_transfer, late_events = _validate_batch_transfer_and_events(
        batch,
        field,
        batch_head=core["batch_head"],
        sources=core["sources"],
    )
    repair_proof = _validate_batch_repair_proof(
        batch,
        field,
        batch_id=core["batch_id"],
        base_sha=core["base_sha"],
        batch_head=core["batch_head"],
        repair_commit=core["repair_commit"],
    )
    included_numbers = [int(source["number"]) for source in _included_sources_from(core["sources"])]
    reviewer_decision = _validate_batch_reviewer_decision(
        batch,
        field,
        batch_head=core["batch_head"],
        repair_commit=core["repair_commit"],
        repair_proof=repair_proof,
        numbers=included_numbers,
    )
    repair_validation = _validate_batch_repair_validation(
        batch,
        field,
        batch_head=core["batch_head"],
        repair_commit=core["repair_commit"],
        repair_proof=repair_proof,
    )
    delivery_raw = batch.get("delivery")
    delivery = (
        None
        if delivery_raw is None
        else _validate_delivery(
            delivery_raw,
            f"{field}.delivery",
            status=core["status"],
            landing_commit=metadata["landing_commit"],
            sources=core["sources"],
        )
    )
    deferral_raw = batch.get("delivery_deferral")
    delivery_deferral = (
        None
        if deferral_raw is None
        else _validate_delivery_deferral(
            deferral_raw,
            f"{field}.delivery_deferral",
            status=core["status"],
            landing_commit=metadata["landing_commit"],
        )
    )
    if delivery is not None and delivery_deferral is not None:
        raise ManifestInvalidError(f"{field} cannot carry both a delivery manifest and a delivery deferral")
    isolation = _validate_batch_isolation_record(
        batch,
        field,
        base_sha=core["base_sha"],
        batch_head=core["batch_head"],
        sources=core["sources"],
        status=core["status"],
        landing_commit=metadata["landing_commit"],
    )
    return {
        "batch_id": core["batch_id"],
        "status": core["status"],
        "base_sha": core["base_sha"],
        "sources": core["sources"],
        "batch_head": core["batch_head"],
        "validation_attempts": core["attempts"],
        "repair_commit": core["repair_commit"],
        "approval": metadata["approval"],
        "landing_commit": metadata["landing_commit"],
        "reason": metadata["reason"],
        "created_revision": metadata["created_revision"],
        "authority_transfer": authority_transfer,
        "late_events": late_events,
        "delivery": delivery,
        "delivery_deferral": delivery_deferral,
        "repair_proof": repair_proof,
        "reviewer_decision": reviewer_decision,
        "repair_validation": repair_validation,
        "isolation": isolation,
    }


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


def _check_source_entry(
    batch_id: str,
    batch: Mapping[str, Any],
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
    if _holds_source_reservation(batch) and source["state"] != SOURCE_RELEASED:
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
            _check_source_entry(batch_id, batch, source, seen_heads, unresolved_owner)
            source_numbers.add(source["number"])
    return source_numbers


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


def _holds_source_reservation(batch: Mapping[str, Any]) -> bool:
    """True when a batch still holds PR-number reservations for its sources.

    Active/uncertain batches and a generic parked batch hold reservations until
    a confirmed abort. A batch parked by failure isolation instead parks only
    the exact unresolved revisions: its source PR numbers are not locked, so a
    newer head SHA on the same PR is new work while the parked revision remains
    excluded by ``parked_revision_reason``.
    """
    if batch["status"] in {BATCH_ACTIVE, BATCH_UNCERTAIN}:
        return True
    if batch["status"] == BATCH_PARKED:
        return batch.get("isolation") is None
    return False


def _artefact_invariant_problem(
    key: str,
    artefact: Mapping[str, Any],
    batches: Mapping[str, Any],
    seen_heads: Mapping[str, str],
    source_numbers: set[int],
) -> str | None:
    batch_id = artefact["batch_id"]
    if batch_id is not None and batch_id not in batches:
        return f"artefact PR #{artefact['number']} references unknown batch {batch_id!r}"
    if artefact["number"] in source_numbers:
        return f"artefact PR #{artefact['number']} is also recorded as a batch source"
    if artefact["head_sha"] is not None and artefact["head_sha"] in seen_heads:
        return f"artefact revision {artefact['head_sha']} is also recorded as a batch source"
    if key != str(artefact["number"]):
        return "artefact map key mismatch"
    return None


def _check_artefact_invariants(
    artefacts: Mapping[str, Mapping[str, Any]],
    batches: Mapping[str, Any],
    seen_heads: Mapping[str, str],
    source_numbers: set[int],
) -> None:
    for key, artefact in artefacts.items():
        problem = _artefact_invariant_problem(key, artefact, batches, seen_heads, source_numbers)
        if problem is not None:
            raise ManifestInvalidError(problem)


def validate_manifest(manifest: object) -> dict[str, Any]:
    """Strictly validate a manifest; raise ``ManifestInvalidError`` on any defect.

    ``artefacts`` is additive and optional: a legacy schema_version-1 manifest
    written before batch artefacts existed (the live ``merge-train-state``
    manifest is one) validates with an empty artefact map. The returned mapping
    is the canonical validated form, which always carries ``artefacts`` (and the
    optional batch fields) so a transition persists the migrated shape.
    """
    data = _require_dict(manifest, "manifest")
    _require_exact_keys(data, MANIFEST_KEYS, "manifest", optional=MANIFEST_OPTIONAL_KEYS)
    schema_version = data["schema_version"]
    if not _is_int(schema_version) or schema_version != SCHEMA_VERSION:
        raise ManifestInvalidError(f"manifest schema_version must be {SCHEMA_VERSION}, got {schema_version!r}")
    revision = data["revision"]
    if not _is_int(revision) or revision < 0:
        raise ManifestInvalidError("manifest revision must be a non-negative integer")
    batches = _validate_batches(data["batches"])
    artefacts_raw = _require_dict(data.get("artefacts", {}), "artefacts")
    if len(artefacts_raw) > MAX_ARTEFACTS:
        raise ManifestInvalidError(f"manifest carries more than {MAX_ARTEFACTS} artefacts")
    artefacts: dict[str, Any] = {}
    for key, artefact_value in artefacts_raw.items():
        artefact, canonical_key = _validate_artefact(key, artefact_value)
        artefacts[canonical_key] = artefact

    # Cross-batch invariants: a revision may be held by only one batch at a
    # time (released revisions from an aborted or partially landed batch may be
    # re-reserved); an unresolved batch owns its source PR numbers exclusively;
    # landed revisions are never re-reserved; artefact PRs are never sources.
    seen_heads: dict[str, str] = {}
    unresolved_owner: dict[int, str] = {}
    source_numbers = _check_source_invariants(batches, seen_heads, unresolved_owner)
    _check_artefact_invariants(artefacts, batches, seen_heads, source_numbers)
    return {
        "schema_version": schema_version,
        "revision": revision,
        "batches": batches,
        "artefacts": artefacts,
    }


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


_TERMINAL_PRUNE_PRIORITY = {BATCH_ABORTED: 0, BATCH_PARTIALLY_LANDED: 1, BATCH_LANDED: 2}


def _prune_terminal_batches(working: dict[str, Any]) -> None:
    """Bound terminal-batch history so the hard batch cap can never wedge admission.

    Aborted batches carry no correctness state and are dropped first, then old
    partially landed and landed batches (whose landed sources retain their
    non-readmission record while retained). Unresolved batches are never pruned:
    only a confirmed abort releases them.
    """
    batches = working["batches"]
    terminal = [(batch_id, batch) for batch_id, batch in batches.items() if batch["status"] in TERMINAL_BATCH_STATUSES]
    excess = len(terminal) - MAX_RETAINED_TERMINAL_BATCHES
    if excess <= 0:
        return
    terminal.sort(key=lambda item: (_TERMINAL_PRUNE_PRIORITY[item[1]["status"]], item[1]["created_revision"], item[0]))
    pruned = {batch_id for batch_id, _batch in terminal[:excess]}
    for batch_id in pruned:
        del batches[batch_id]
    artefacts = working.get("artefacts")
    if isinstance(artefacts, dict):
        for key in [key for key, artefact in artefacts.items() if isinstance(artefact, Mapping) and artefact.get("batch_id") in pruned]:
            del artefacts[key]


def _apply_transition(state: dict[str, Any], operation: Callable[[dict[str, Any]], dict[str, Any]]) -> dict[str, Any]:
    """Apply one transition atomically in memory; leave ``state`` untouched on error."""
    working = copy.deepcopy(validate_manifest(state))
    result = operation(working)
    changed = bool(result.get("changed"))
    if changed:
        working["revision"] = int(working["revision"]) + 1
        _prune_terminal_batches(working)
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
        if _holds_source_reservation(other):
            for source in other["sources"]:
                if source["state"] == SOURCE_RELEASED:
                    continue
                unresolved_numbers[source["number"]] = other_id
                unresolved_revisions[source["head_sha"]] = other_id
    return unresolved_numbers, unresolved_revisions


def _index_parked_revisions(batches: Mapping[str, Any]) -> dict[str, str]:
    parked_revisions: dict[str, str] = {}
    for other_id, other in batches.items():
        for source in other["sources"]:
            if source["state"] == SOURCE_PARKED:
                parked_revisions[source["head_sha"]] = other_id
    return parked_revisions


def _reject_reservation_conflict(
    source: Mapping[str, Any],
    *,
    landed_revisions: Mapping[str, str],
    parked_revisions: Mapping[str, str],
    unresolved_numbers: Mapping[int, str],
    unresolved_revisions: Mapping[str, str],
) -> None:
    number = source["number"]
    head_sha = source["head_sha"]
    if head_sha in landed_revisions:
        raise BatchStateError(f"source revision {head_sha} already landed in batch {landed_revisions[head_sha]!r}; a landed revision is never re-admitted")
    if head_sha in parked_revisions:
        raise BatchStateError(f"source revision {head_sha} is parked in batch {parked_revisions[head_sha]!r}; an unresolved parked revision is never re-admitted unchanged")
    if number in unresolved_numbers:
        raise BatchStateError(f"PR #{number} is already reserved by batch {unresolved_numbers[number]!r}; refusing double admission")
    if head_sha in unresolved_revisions:
        raise BatchStateError(f"revision {head_sha} is already reserved by batch {unresolved_revisions[head_sha]!r}; refusing double admission")


def _reserve_impl(working: dict[str, Any], batch_id: str, base_sha: str, sources: list[dict[str, Any]]) -> dict[str, Any]:
    _validate_batch_id(batch_id)
    base_sha = _require_sha(base_sha, "base_sha")
    existing_result = _existing_batch_result(working, batch_id, base_sha, sources)
    if existing_result is not None:
        return existing_result

    landed_revisions = _index_landed_revisions(working["batches"])
    parked_revisions = _index_parked_revisions(working["batches"])
    unresolved_numbers, unresolved_revisions = _index_unresolved_sources(working["batches"])
    artefact_numbers = {int(number) for number in working.get("artefacts", {})}
    artefact_heads = {entry["head_sha"] for entry in working.get("artefacts", {}).values() if entry["head_sha"] is not None}
    for source in sources:
        _reject_reservation_conflict(
            source,
            landed_revisions=landed_revisions,
            parked_revisions=parked_revisions,
            unresolved_numbers=unresolved_numbers,
            unresolved_revisions=unresolved_revisions,
        )
        if source["number"] in artefact_numbers or source["head_sha"] in artefact_heads:
            raise BatchStateError(f"PR #{source['number']} / revision {source['head_sha']} is a batch artefact and cannot be reserved as a source")

    batch = {
        "batch_id": batch_id,
        "status": BATCH_ACTIVE,
        "base_sha": base_sha,
        "sources": sources,
        "batch_head": None,
        "validation_attempts": [],
        "approval": None,
        "landing_commit": None,
        "reason": "",
        "created_revision": int(working["revision"]) + 1,
        "repair_commit": None,
        "authority_transfer": None,
        "late_events": [],
        "repair_proof": None,
        "reviewer_decision": None,
        "repair_validation": None,
        "isolation": None,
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
        if by_number[number]["state"] == SOURCE_RELEASED:
            raise BatchStateError(f"PR #{number} is released (excluded from batch {batch_id!r}); refusing to record a squash commit")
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


def _normalise_build_merged_prs(merged_prs: object, batch_id: str, source_numbers: set[int]) -> list[int]:
    if not isinstance(merged_prs, Sequence) or isinstance(merged_prs, (str, bytes)):
        raise ManifestInvalidError("merged_prs must be a list of PR numbers")
    validated: list[int] = []
    for index, item in enumerate(merged_prs):
        if not _is_int(item):
            raise ManifestInvalidError(f"merged_prs[{index}] must be an integer PR number")
        number = _validate_pr_number(item, f"merged_prs[{index}]")
        validated.append(number)
    if not validated:
        raise ManifestInvalidError("merged_prs must name at least one included source PR")
    if len(set(validated)) != len(validated):
        raise ManifestInvalidError("merged_prs contains duplicate PR numbers")
    unknown = sorted(set(validated) - source_numbers)
    if unknown:
        raise ManifestInvalidError(f"merged_prs names PR(s) {unknown} that are not reserved sources of batch {batch_id!r}")
    return validated


def _record_build_sources_impl(
    working: dict[str, Any],
    batch_id: str,
    merged_prs: Sequence[int],
    squash_commits: Mapping[int, str],
) -> dict[str, Any]:
    batch = _get_batch(working, batch_id)
    if batch["status"] != BATCH_ACTIVE:
        raise BatchStateError(f"cannot record squash commits for batch {batch_id!r} in status {batch['status']!r}")
    if batch.get("authority_transfer") is not None:
        raise BatchStateError(f"cannot record build composition for batch {batch_id!r}: authority has already transferred")
    by_number = {int(source["number"]): source for source in batch["sources"]}
    merged = _normalise_build_merged_prs(merged_prs, batch_id, set(by_number))
    merged_numbers = set(merged)
    if not isinstance(squash_commits, Mapping) or not squash_commits:
        raise ManifestInvalidError("squash_commits must map every included source PR to its squash commit")
    validated: dict[int, str] = {}
    for raw_number, raw_sha in squash_commits.items():
        if not _is_int(raw_number):
            raise ManifestInvalidError("squash commit map keys must be integer PR numbers")
        number = int(raw_number)
        if number not in by_number:
            raise ManifestInvalidError(f"squash commit names unknown PR #{number} for batch {batch_id!r}")
        if number not in merged_numbers:
            raise ManifestInvalidError(f"squash commit names PR #{number}, which is not an included (merged) source of batch {batch_id!r}")
        validated[number] = _require_sha(raw_sha, f"squash_commits[{number}]")
    missing_commits = sorted(merged_numbers - set(validated))
    if missing_commits:
        raise ManifestInvalidError(f"squash_commits is missing the squash commit for included source PR(s) {missing_commits}")
    for number in merged:
        if by_number[number]["state"] == SOURCE_RELEASED:
            raise BatchStateError(f"PR #{number} was released (excluded) in batch {batch_id!r}; refusing to re-include it")
    changed = False
    excluded: list[int] = []
    for source in batch["sources"]:
        number = int(source["number"])
        if number in merged_numbers:
            sha = validated[number]
            existing = source["squash_commit"]
            if existing is not None and existing != sha:
                raise BatchStateError(f"PR #{number} already has a recorded squash commit {existing}; refusing to rewrite it")
            if existing is None:
                source["squash_commit"] = sha
                changed = True
            continue
        excluded.append(number)
        if source["state"] != SOURCE_RELEASED:
            source["state"] = SOURCE_RELEASED
            changed = True
        if source["squash_commit"] is not None:
            source["squash_commit"] = None
            changed = True
    return {
        "changed": changed,
        "batch_id": batch_id,
        "recorded": len(merged),
        "excluded": sorted(excluded),
    }


def record_build_sources(
    state: dict[str, Any],
    batch_id: str,
    *,
    merged_prs: Sequence[int],
    squash_commits: Mapping[int, str],
) -> dict[str, Any]:
    """Record a build composition: squash commits for merged sources, RELEASED for excluded.

    ``merged_prs`` must name a non-empty subset of the batch's reserved source
    PRs with no duplicates. Every source not named there (excluded by the build
    for a migration collision or no_changes) is recorded explicitly RELEASED
    with any squash commit cleared. Exactly one squash commit must be recorded
    for each merged (included) source; the batch's exactly-one-commit-per-
    included-source guarantee is preserved.
    """
    return _apply_transition(state, lambda working: _record_build_sources_impl(working, batch_id, merged_prs, squash_commits))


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
    """Append one idempotent validation attempt (started)."""
    return _apply_transition(state, lambda working: _record_validation_attempt_impl(working, batch_id, attempt_key, outcome=outcome, head_sha=head_sha))


def _validated_repair_inputs(
    batch: Mapping[str, Any],
    batch_id: str,
    repair_commit: str,
    batch_head: str,
    repair_proof: Mapping[str, Any] | None,
) -> tuple[str, str, dict[str, Any] | None]:
    if batch["status"] != BATCH_ACTIVE:
        raise BatchStateError(f"cannot record a repair for batch {batch_id!r} in status {batch['status']!r}")
    if batch.get("authority_transfer") is not None:
        raise BatchStateError(f"cannot repair batch {batch_id!r}: authority has already transferred to the batch")
    validated_commit = _require_sha(repair_commit, "repair_commit")
    validated_head = _require_sha(batch_head, "batch_head")
    proof = None if repair_proof is None else _validate_repair_proof(repair_proof, "repair_proof")
    if proof is not None:
        if proof["batch_id"] != batch_id:
            raise ManifestInvalidError(f"repair_proof must bind batch {batch_id!r}")
        if proof["base_sha"] != batch["base_sha"]:
            raise ManifestInvalidError("repair_proof must bind the recorded batch base_sha")
        if proof["repair_commit"] != validated_commit or proof["repaired_head"] != validated_head:
            raise ManifestInvalidError("repair_proof must bind the exact repair commit and repaired head")
    return validated_commit, validated_head, proof


def _check_existing_repair(
    batch: Mapping[str, Any],
    batch_id: str,
    *,
    repair_commit: str,
    batch_head: str,
    proof: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    if batch.get("repair_commit") is not None:
        if batch.get("repair_commit") == repair_commit and batch["batch_head"] == batch_head:
            existing_proof = batch.get("repair_proof")
            if proof is None or existing_proof == proof:
                return {"changed": False, "batch_id": batch_id, "repair_commit": repair_commit}
            raise BatchStateError(f"batch {batch_id!r} already recorded a different repair proof; refusing to rewrite it")
        raise BatchStateError(f"batch {batch_id!r} already recorded one repair cycle; refusing a second repair for the same composition")
    current_head = batch["batch_head"]
    if current_head is None:
        raise BatchStateError(f"batch {batch_id!r} has no recorded batch head before repair")
    if batch_head == current_head:
        raise BatchStateError("a repair must bind a new batch head; refusing an unchanged repair head")
    if proof is not None and proof["candidate_sha"] != current_head:
        raise BatchStateError(f"stale repair proof: candidate {proof['candidate_sha']} does not match the recorded pre-repair batch head {current_head}")
    return None


def _record_repair_impl(
    working: dict[str, Any],
    batch_id: str,
    repair_commit: str,
    batch_head: str,
    repair_proof: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    batch = _get_batch(working, batch_id)
    repair_commit, batch_head, proof = _validated_repair_inputs(batch, batch_id, repair_commit, batch_head, repair_proof)
    existing = _check_existing_repair(batch, batch_id, repair_commit=repair_commit, batch_head=batch_head, proof=proof)
    if existing is not None:
        return existing
    batch["repair_commit"] = repair_commit
    batch["batch_head"] = batch_head
    batch["repair_proof"] = proof
    batch["reviewer_decision"] = None
    batch["repair_validation"] = None
    # An approval bound the pre-repair head only; a repaired head needs fresh approval.
    batch["approval"] = None
    batch["reason"] = ""
    for source in batch["sources"]:
        if source["state"] in {SOURCE_RESERVED, SOURCE_VALIDATING, SOURCE_REPAIRED}:
            source["state"] = SOURCE_REPAIRED
    return {"changed": True, "batch_id": batch_id, "repair_commit": repair_commit, "batch_head": batch_head}


def record_repair(
    state: dict[str, Any],
    batch_id: str,
    *,
    repair_commit: str,
    batch_head: str,
    repair_proof: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Record the single repair commit and new batch head (idempotent)."""
    return _apply_transition(state, lambda working: _record_repair_impl(working, batch_id, repair_commit, batch_head, repair_proof))


def record_repair_publication(
    state: dict[str, Any],
    batch_id: str,
    *,
    composition_fingerprint: str,
    base_sha: str,
    candidate_sha: str,
    repair_commit: str,
    repaired_head: str,
    patch_sha256: str,
    files: Sequence[str],
    published_by: str,
    applied_at: str,
) -> dict[str, Any]:
    """Record one trusted-workflow patch publication as the single repair cycle."""
    proof = {
        "batch_id": batch_id,
        "composition_fingerprint": composition_fingerprint,
        "base_sha": base_sha,
        "candidate_sha": candidate_sha,
        "repair_commit": repair_commit,
        "repaired_head": repaired_head,
        "patch_sha256": patch_sha256,
        "files": list(files),
        "published_by": published_by,
        "applied_at": applied_at,
    }
    return _apply_transition(state, lambda working: _record_repair_impl(working, batch_id, repair_commit, repaired_head, proof))


def _record_repair_proof_impl(working: dict[str, Any], batch_id: str, proof: Mapping[str, Any]) -> dict[str, Any]:
    batch = _get_batch(working, batch_id)
    validated = _validate_repair_proof(proof, "repair_proof")
    if batch.get("repair_commit") is None or batch["batch_head"] is None:
        raise BatchStateError(f"cannot record repair proof for batch {batch_id!r} before its repair commit")
    if batch.get("repair_proof") is not None:
        if batch.get("repair_proof") == validated:
            return {"changed": False, "batch_id": batch_id, "repair_proof": validated}
        raise BatchStateError(f"batch {batch_id!r} already carries a different repair proof; refusing to rewrite it")
    if validated["batch_id"] != batch_id or validated["base_sha"] != batch["base_sha"]:
        raise ManifestInvalidError("repair_proof must bind this batch and its recorded base_sha")
    if validated["repair_commit"] != batch.get("repair_commit") or validated["repaired_head"] != batch["batch_head"]:
        raise ManifestInvalidError("repair_proof must bind the recorded repair commit and repaired head")
    batch["repair_proof"] = validated
    return {"changed": True, "batch_id": batch_id, "repair_proof": validated}


def record_repair_proof(state: dict[str, Any], batch_id: str, *, proof: Mapping[str, Any]) -> dict[str, Any]:
    """Attach the trusted publication proof to an already recorded repair (idempotent)."""
    return _apply_transition(state, lambda working: _record_repair_proof_impl(working, batch_id, proof))


def _validate_reviewer_decision_against_batch(batch: Mapping[str, Any], validated: Mapping[str, Any]) -> None:
    if validated["batch_head"] != batch["batch_head"]:
        raise BatchStateError(f"reviewer decision binds {validated['batch_head']}, not the repaired batch head {batch['batch_head']}")
    if validated["repair_commit"] != batch.get("repair_commit"):
        raise BatchStateError(f"reviewer decision binds repair commit {validated['repair_commit']}, not {batch.get('repair_commit')}")
    proof = batch.get("repair_proof")
    if proof is not None:
        if validated["candidate_sha"] != proof["candidate_sha"]:
            raise BatchStateError("stale reviewer decision: candidate_sha does not match the repair proof")
        if validated["composition_fingerprint"] != proof["composition_fingerprint"]:
            raise BatchStateError("stale reviewer decision: composition_fingerprint does not match the repair proof")
        if validated["reviewer"].lower() == proof["published_by"].lower():
            raise BatchStateError("self-approval refused: reviewer must be independent of the publication identity")
    source_numbers = [int(source["number"]) for source in _included_sources_from(batch["sources"])]
    if sorted(validated["source_prs"]) != sorted(source_numbers):
        raise BatchStateError("reviewer decision must cover every original source PR requirement (included sources only)")


def _store_reviewer_decision(
    batch: dict[str, Any],
    batch_id: str,
    validated: dict[str, Any],
) -> dict[str, Any]:
    existing = batch.get("reviewer_decision")
    if existing is not None:
        if existing == validated:
            return {"changed": False, "batch_id": batch_id, "reviewer_decision": validated}
        raise BatchStateError(f"batch {batch_id!r} already carries a different reviewer decision; refusing to rewrite it")
    batch["reviewer_decision"] = validated
    return {"changed": True, "batch_id": batch_id, "reviewer_decision": validated}


def _record_reviewer_decision_impl(
    working: dict[str, Any],
    batch_id: str,
    *,
    batch_head: str,
    repair_commit: str,
    composition_fingerprint: str,
    candidate_sha: str,
    reviewer: str,
    decision: str,
    source_prs: Sequence[int],
    combined_diff_sha256: str,
    decided_at: str,
) -> dict[str, Any]:
    batch = _get_batch(working, batch_id)
    if batch["status"] != BATCH_ACTIVE:
        raise BatchStateError(f"cannot record a reviewer decision for batch {batch_id!r} in status {batch['status']!r}")
    if batch.get("repair_commit") is None or batch["batch_head"] is None:
        raise BatchStateError(f"cannot record a reviewer decision for batch {batch_id!r} before its repair commit")
    normalised = {
        "batch_head": batch_head,
        "repair_commit": repair_commit,
        "composition_fingerprint": composition_fingerprint,
        "candidate_sha": candidate_sha,
        "reviewer": reviewer,
        "decision": decision,
        "source_prs": list(source_prs),
        "combined_diff_sha256": combined_diff_sha256,
        "decided_at": decided_at,
    }
    validated = _validate_reviewer_decision(normalised, "reviewer_decision")
    _validate_reviewer_decision_against_batch(batch, validated)
    return _store_reviewer_decision(batch, batch_id, validated)


def record_reviewer_decision(
    state: dict[str, Any],
    batch_id: str,
    *,
    batch_head: str,
    repair_commit: str,
    composition_fingerprint: str,
    candidate_sha: str,
    reviewer: str,
    decision: str,
    source_prs: Sequence[int],
    combined_diff_sha256: str,
    decided_at: str,
) -> dict[str, Any]:
    """Record one independent reviewer decision bound to the repaired head (idempotent)."""
    return _apply_transition(
        state,
        lambda working: _record_reviewer_decision_impl(
            working,
            batch_id,
            batch_head=batch_head,
            repair_commit=repair_commit,
            composition_fingerprint=composition_fingerprint,
            candidate_sha=candidate_sha,
            reviewer=reviewer,
            decision=decision,
            source_prs=source_prs,
            combined_diff_sha256=combined_diff_sha256,
            decided_at=decided_at,
        ),
    )


def record_review_decision(state: dict[str, Any], batch_id: str, **kwargs: Any) -> dict[str, Any]:
    """Alias for :func:`record_reviewer_decision`."""
    return record_reviewer_decision(state, batch_id, **kwargs)


def _require_repairable_batch(working: dict[str, Any], batch_id: str) -> dict[str, Any]:
    batch = _get_batch(working, batch_id)
    if batch["status"] != BATCH_ACTIVE:
        raise BatchStateError(f"cannot record a repair validation run for batch {batch_id!r} in status {batch['status']!r}")
    if batch.get("repair_commit") is None or batch["batch_head"] is None:
        raise BatchStateError(f"cannot record a repair validation run for batch {batch_id!r} before its repair commit")
    return batch


def _validate_repair_validation_binding(batch: dict[str, Any], validated: dict[str, Any]) -> None:
    if validated["repair_commit"] != batch.get("repair_commit"):
        raise BatchStateError(f"repair validation binds repair commit {validated['repair_commit']}, not {batch.get('repair_commit')}")
    if validated["head_sha"] != batch["batch_head"] or validated["batch_head"] != batch["batch_head"]:
        raise BatchStateError(f"repair validation binds head {validated['head_sha']}, not the exact repaired head {batch['batch_head']}")
    proof = batch.get("repair_proof")
    if proof is not None and validated["composition_fingerprint"] != proof["composition_fingerprint"]:
        raise BatchStateError("stale repair validation: composition_fingerprint does not match the repair proof")
    if validated["outcome"] == "success" and validated["failed_jobs"]:
        raise BatchStateError("a successful repair validation run cannot record failed jobs")


def _existing_repair_validation_result(batch: dict[str, Any], batch_id: str, validated: dict[str, Any]) -> dict[str, Any] | None:
    existing = batch.get("repair_validation")
    if existing is None:
        return None
    if existing == validated:
        return {"changed": False, "batch_id": batch_id, "repair_validation": validated}
    same_binding = all(existing[field] == validated[field] for field in ("batch_head", "head_sha", "repair_commit", "composition_fingerprint"))
    # A flaky/infrastructure failure is not a verdict on the repaired head:
    # allow a later green revalidation to replace it once, bound to the
    # same repaired head, repair commit and composition fingerprint. A
    # green run is never rewritten and a changed head/evidence is refused.
    if same_binding and existing["outcome"] == "failure" and validated["outcome"] == "success":
        batch["repair_validation"] = validated
        return {"changed": True, "batch_id": batch_id, "repair_validation": validated}
    if same_binding and existing["outcome"] == "success":
        raise BatchStateError(f"batch {batch_id!r} already carries a different repair validation run; refusing to overwrite successful validation evidence")
    raise BatchStateError(f"batch {batch_id!r} already carries a different repair validation run; refusing to rewrite it")


def _record_repair_validation_impl(
    working: dict[str, Any],
    batch_id: str,
    *,
    head_sha: str,
    repair_commit: str,
    composition_fingerprint: str,
    run_id: str,
    run_url: str,
    outcome: str,
    failed_jobs: Sequence[str],
    completed_at: str,
) -> dict[str, Any]:
    batch = _require_repairable_batch(working, batch_id)
    normalised = {
        "batch_head": batch["batch_head"],
        "repair_commit": repair_commit,
        "composition_fingerprint": composition_fingerprint,
        "head_sha": head_sha,
        "run_id": run_id,
        "run_url": run_url,
        "outcome": outcome,
        "failed_jobs": list(failed_jobs),
        "completed_at": completed_at,
    }
    validated = _validate_repair_validation(normalised, "repair_validation")
    _validate_repair_validation_binding(batch, validated)
    existing_result = _existing_repair_validation_result(batch, batch_id, validated)
    if existing_result is not None:
        return existing_result
    batch["repair_validation"] = validated
    return {"changed": True, "batch_id": batch_id, "repair_validation": validated}


def record_repair_validation(
    state: dict[str, Any],
    batch_id: str,
    *,
    head_sha: str,
    repair_commit: str,
    composition_fingerprint: str,
    run_id: str,
    run_url: str,
    outcome: str,
    failed_jobs: Sequence[str] = (),
    completed_at: str = "",
) -> dict[str, Any]:
    """Record the full validation run bound to the exact repaired head (idempotent)."""
    if not completed_at:
        completed_at = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return _apply_transition(
        state,
        lambda working: _record_repair_validation_impl(
            working,
            batch_id,
            head_sha=head_sha,
            repair_commit=repair_commit,
            composition_fingerprint=composition_fingerprint,
            run_id=run_id,
            run_url=run_url,
            outcome=outcome,
            failed_jobs=failed_jobs,
            completed_at=completed_at,
        ),
    )


def record_validation_run(state: dict[str, Any], batch_id: str, **kwargs: Any) -> dict[str, Any]:
    """Alias for :func:`record_repair_validation`."""
    return record_repair_validation(state, batch_id, **kwargs)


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


def _record_authority_transfer_impl(working: dict[str, Any], batch_id: str, batch_head: str, transferred_at: str) -> dict[str, Any]:
    batch = _get_batch(working, batch_id)
    if batch["status"] != BATCH_ACTIVE:
        raise BatchStateError(f"cannot transfer authority for batch {batch_id!r} in status {batch['status']!r}; only an active batch can transfer")
    batch_head = _require_sha(batch_head, "batch_head")
    recorded_head = batch["batch_head"]
    if recorded_head is None:
        raise BatchStateError(f"batch {batch_id!r} has no recorded combined batch head; authority cannot transfer")
    if recorded_head != batch_head:
        raise BatchStateError(f"authority transfer head {batch_head} does not match the recorded combined batch head {recorded_head}")
    _parse_iso_timestamp(transferred_at, "transferred_at")
    snapshots = [{"number": source["number"], "head_sha": source["head_sha"]} for source in _included_sources_from(batch["sources"])]
    if not snapshots:
        raise BatchStateError(f"batch {batch_id!r} has no included sources to transfer authority over")
    existing = batch.get("authority_transfer")
    if existing is not None:
        if existing["batch_head"] == batch_head and existing["sources"] == snapshots:
            return {"changed": False, "batch_id": batch_id, "authority_transfer": existing}
        raise BatchStateError(f"batch {batch_id!r} already carries a different authority transfer; refusing to rewrite it")
    batch["authority_transfer"] = {
        "batch_head": batch_head,
        "transferred_at": transferred_at,
        "sources": snapshots,
    }
    return {"changed": True, "batch_id": batch_id, "authority_transfer": batch["authority_transfer"]}


def record_authority_transfer(state: dict[str, Any], batch_id: str, *, batch_head: str, transferred_at: str) -> dict[str, Any]:
    """Record the explicit authority transfer binding the batch head and pinned sources (idempotent)."""
    return _apply_transition(state, lambda working: _record_authority_transfer_impl(working, batch_id, batch_head, transferred_at))


def _record_late_events_impl(working: dict[str, Any], batch_id: str, events: Sequence[object]) -> dict[str, Any]:
    batch = _get_batch(working, batch_id)
    if batch.get("authority_transfer") is None:
        raise BatchStateError(f"cannot record late events for batch {batch_id!r} before its authority transfer")
    if not isinstance(events, Sequence) or isinstance(events, (str, bytes)):
        raise ManifestInvalidError("late events must be a sequence")
    validated = [_validate_late_event(item, f"late_events[{index}]") for index, item in enumerate(events)]
    existing = batch.setdefault("late_events", [])
    if not isinstance(existing, list):
        raise ManifestInvalidError(f"batch {batch_id!r} late_events is malformed")
    added = 0
    for event in validated:
        if event not in existing:
            existing.append(event)
            added += 1
    if len(existing) > MAX_LATE_EVENTS:
        raise BatchStateError(f"batch {batch_id!r} has more than the maximum {MAX_LATE_EVENTS} late events")
    return {"changed": added > 0, "batch_id": batch_id, "recorded": len(existing), "added": added}


def record_late_events(state: dict[str, Any], batch_id: str, events: Sequence[object]) -> dict[str, Any]:
    """Append idempotent late-event audit records after authority transfer (never alters landing)."""
    return _apply_transition(state, lambda working: _record_late_events_impl(working, batch_id, events))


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
    if batch["status"] == BATCH_PARTITIONED:
        raise BatchStateError(f"cannot land batch {batch_id!r}: it was partitioned by failure isolation and its healthy sources must be freshly re-composed and validated")
    batch_head = batch["batch_head"]
    if batch_head is None:
        raise BatchStateError(f"cannot land batch {batch_id!r}: no combined batch head was recorded")
    _bind_landing_approval(batch, batch_id, batch_head, approver)
    batch["status"] = BATCH_LANDED
    batch["landing_commit"] = landing_commit
    batch["reason"] = ""
    for source in batch["sources"]:
        if source["state"] == SOURCE_RELEASED:
            continue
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
    all_numbers = {int(source["number"]) for source in batch["sources"]}
    included_numbers = {int(source["number"]) for source in _included_sources_from(batch["sources"])}
    unknown = sorted(merged_prs - all_numbers)
    if unknown:
        raise BatchStateError(f"merged PR(s) {unknown} are not sources of batch {batch_id!r}")
    if not merged_prs:
        raise BatchStateError("a partial landing requires at least one merged source PR")
    excluded_merged = sorted(merged_prs - included_numbers)
    if excluded_merged:
        raise BatchStateError(f"merged PR(s) {excluded_merged} are released/excluded from batch {batch_id!r}; they cannot be recorded as landed")
    # Missing is computed only over the batch's included/non-released sources;
    # a source already released because the build excluded it is not missing.
    missing = included_numbers - merged_prs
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
    """Record a partial landing: merged sources stay landed, unmerged included sources release."""
    raw_numbers = list(merged_prs)
    validated = [_validate_pr_number(number, "merged_prs") for number in raw_numbers]
    if len(set(validated)) != len(validated):
        raise ManifestInvalidError("merged_prs contains duplicate PR numbers")
    merged = set(validated)
    return _apply_transition(state, lambda working: _record_partial_landing_impl(working, batch_id, landing_commit, merged, approver))


def _mark_parked_impl(working: dict[str, Any], batch_id: str, reason: str) -> dict[str, Any]:
    batch = _get_batch(working, batch_id)
    reason = _require_str(reason, "reason", max_length=MAX_REASON_LENGTH)
    if batch["status"] == BATCH_PARKED:
        return {"changed": False, "batch_id": batch_id, "status": BATCH_PARKED, "reason": batch["reason"]}
    if batch["status"] in {BATCH_LANDED, BATCH_PARTIALLY_LANDED, BATCH_ABORTED, BATCH_PARTITIONED}:
        raise BatchStateError(f"cannot park batch {batch_id!r} in status {batch['status']!r}")
    batch["status"] = BATCH_PARKED
    batch["reason"] = reason
    for source in batch["sources"]:
        if source["state"] == SOURCE_RELEASED:
            continue
        source["state"] = SOURCE_PARKED
    return {"changed": True, "batch_id": batch_id, "status": BATCH_PARKED, "reason": reason}


def mark_parked(state: dict[str, Any], batch_id: str, *, reason: str) -> dict[str, Any]:
    """Park a batch, holding its reservations until a confirmed abort."""
    return _apply_transition(state, lambda working: _mark_parked_impl(working, batch_id, reason))


def _normalise_outcome_key(key: object) -> object:
    if isinstance(key, int) and not isinstance(key, bool):
        return str(key)
    return key


def _isolation_outcome_counts(validated: Mapping[str, Any]) -> tuple[int, int]:
    outcomes = validated["member_outcomes"].values()
    parked_count = sum(1 for outcome in outcomes if outcome != "healthy")
    released_count = sum(1 for outcome in outcomes if outcome == "healthy")
    return parked_count, released_count


def _isolation_transition_result(
    batch_id: str,
    status: str,
    validated: Mapping[str, Any],
    *,
    changed: bool,
) -> dict[str, Any]:
    parked_count, released_count = _isolation_outcome_counts(validated)
    return {
        "changed": changed,
        "batch_id": batch_id,
        "status": status,
        "partitioned": status == BATCH_PARTITIONED,
        "parked_count": parked_count,
        "released_count": released_count,
    }


def _existing_isolation_result(
    batch: Mapping[str, Any],
    batch_id: str,
    isolation: Mapping[str, Any],
) -> dict[str, Any]:
    validated = _validate_isolation(
        isolation,
        "isolation",
        base_sha=batch["base_sha"],
        batch_head=batch["batch_head"],
        sources=batch["sources"],
        status=batch["status"],
        source_states={source["state"] for source in batch["sources"]},
    )
    if batch.get("isolation") == validated:
        return _isolation_transition_result(batch_id, str(batch["status"]), validated, changed=False)
    raise BatchStateError(f"batch {batch_id!r} already carries a different isolation result; refusing to rewrite it")


def _normalised_isolation_outcomes(isolation: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    normalised = copy.deepcopy(dict(isolation))
    outcomes_raw = normalised.get("member_outcomes")
    if isinstance(outcomes_raw, dict):
        normalised["member_outcomes"] = {_normalise_outcome_key(key): value for key, value in outcomes_raw.items()}
    outcomes = normalised.get("member_outcomes")
    if not isinstance(outcomes, dict):
        raise ManifestInvalidError("isolation.member_outcomes must be a JSON object")
    return normalised, outcomes


def _validate_isolation_outcome_keys(outcomes: Mapping[str, Any], expected_numbers: set[Any]) -> None:
    actual_keys = set(outcomes.keys())
    if not all(isinstance(key, str) and key.isdigit() for key in actual_keys) or {int(key) for key in actual_keys} != expected_numbers:
        raise ManifestInvalidError(f"isolation.member_outcomes must cover exactly the batch source PRs {sorted(expected_numbers)}")


def _prepare_new_isolation(
    batch: dict[str, Any],
    batch_id: str,
    isolation: Mapping[str, Any],
) -> tuple[str, dict[str, Any]]:
    if batch["status"] != BATCH_ACTIVE:
        raise BatchStateError(f"cannot record failure isolation for batch {batch_id!r} in status {batch['status']!r}")
    if batch.get("authority_transfer") is not None:
        raise BatchStateError(f"cannot isolate batch {batch_id!r}: authority has already transferred to the batch")
    if batch["batch_head"] is None:
        raise BatchStateError(f"cannot isolate batch {batch_id!r}: no recorded combined batch head")
    normalised, outcomes = _normalised_isolation_outcomes(isolation)
    expected_numbers = {source["number"] for source in batch["sources"] if source["state"] != SOURCE_RELEASED}
    if not expected_numbers:
        raise BatchStateError(f"cannot isolate batch {batch_id!r}: no unresolved included sources remain")
    _validate_isolation_outcome_keys(outcomes, expected_numbers)
    # Set the source states that the status validator will require. A source
    # already released by the build (excluded) stays outside the isolation
    # composition and untouched.
    any_healthy = any(value == "healthy" for value in outcomes.values())
    for source in batch["sources"]:
        if source["state"] == SOURCE_RELEASED:
            continue
        outcome = outcomes[str(source["number"])]
        source["state"] = SOURCE_RELEASED if outcome == "healthy" else SOURCE_PARKED
    status = BATCH_PARTITIONED if any_healthy else BATCH_PARKED
    validated = _validate_isolation(
        normalised,
        "isolation",
        base_sha=batch["base_sha"],
        batch_head=batch["batch_head"],
        sources=batch["sources"],
        status=status,
        source_states={source["state"] for source in batch["sources"]},
    )
    return status, validated


def _abandon_isolation_artefacts(
    working: dict[str, Any],
    batch_id: str,
    status: str,
    validated: Mapping[str, Any],
) -> None:
    for artefact in working["artefacts"].values():
        if artefact["batch_id"] == batch_id and artefact["status"] == ARTEFACT_ACTIVE:
            artefact["status"] = ARTEFACT_ABANDONED
            if not artefact["reason"]:
                artefact["reason"] = f"batch {batch_id} {status} after failure isolation: {validated['reason']}"[:MAX_REASON_LENGTH]


def _record_batch_isolation_impl(working: dict[str, Any], batch_id: str, isolation: Mapping[str, Any]) -> dict[str, Any]:
    batch = _get_batch(working, batch_id)
    if batch["status"] in {BATCH_PARKED, BATCH_PARTITIONED}:
        return _existing_isolation_result(batch, batch_id, isolation)
    status, validated = _prepare_new_isolation(batch, batch_id, isolation)
    batch["status"] = status
    batch["reason"] = validated["reason"]
    batch["isolation"] = validated
    _abandon_isolation_artefacts(working, batch_id, status, validated)
    return _isolation_transition_result(batch_id, status, validated, changed=True)


def record_batch_isolation(state: dict[str, Any], batch_id: str, *, isolation: Mapping[str, Any]) -> dict[str, Any]:
    """Apply a concluded isolation: park broken/unresolved revisions, release healthy ones.

    Broken, interaction and unresolved revisions become ``parked`` (excluded
    from re-admission at the same revision); healthy revisions become
    ``released`` and are eligible for a freshly composed and fully validated
    batch. An all-parked conclusion produces a parked batch; any healthy
    release produces a partitioned batch. The original batch can never land.
    """
    return _apply_transition(state, lambda working: _record_batch_isolation_impl(working, batch_id, isolation))


def _delivery_without_timestamp(delivery: Mapping[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in delivery.items() if key != "reconciled_at"}


def _record_delivery_impl(working: dict[str, Any], batch_id: str, delivery: Mapping[str, Any]) -> dict[str, Any]:
    batch = _get_batch(working, batch_id)
    if batch["status"] not in DELIVERY_BATCH_STATUSES or batch["landing_commit"] is None:
        raise BatchStateError(f"cannot record a delivery manifest for batch {batch_id!r} before it has landed")
    validated = _validate_delivery(
        dict(delivery),
        f"batches[{batch_id!r}].delivery",
        status=batch["status"],
        landing_commit=batch["landing_commit"],
        sources=batch["sources"],
    )
    existing = batch.get("delivery")
    if existing is not None:
        if _delivery_without_timestamp(existing) == _delivery_without_timestamp(validated):
            return {"changed": False, "batch_id": batch_id, "delivery": existing, "recorded": True}
        raise BatchStateError(f"batch {batch_id!r} already carries a different durable delivery manifest; refusing to rewrite it")
    batch["delivery"] = validated
    return {"changed": True, "batch_id": batch_id, "delivery": validated, "recorded": True}


def record_delivery(state: dict[str, Any], batch_id: str, delivery: Mapping[str, Any]) -> dict[str, Any]:
    """Store the immutable durable delivery manifest for a landed/partial batch (idempotent)."""
    return _apply_transition(state, lambda working: _record_delivery_impl(working, batch_id, delivery))


def _record_delivery_deferral_impl(
    working: dict[str, Any],
    batch_id: str,
    status: str,
    reason: str,
    recorded_at: str,
) -> dict[str, Any]:
    batch = _get_batch(working, batch_id)
    if batch["status"] not in DELIVERY_BATCH_STATUSES or batch["landing_commit"] is None:
        raise BatchStateError(f"cannot defer delivery for batch {batch_id!r} before it has landed")
    if batch.get("delivery") is not None:
        raise BatchStateError(f"batch {batch_id!r} already carries a durable delivery manifest; refusing a delivery deferral")
    validated = _validate_delivery_deferral(
        {"status": status, "reason": reason, "recorded_at": recorded_at},
        f"batches[{batch_id!r}].delivery_deferral",
        status=batch["status"],
        landing_commit=batch["landing_commit"],
    )
    existing = batch.get("delivery_deferral")
    if existing is not None:
        if existing["status"] == validated["status"] and existing["reason"] == validated["reason"]:
            return {"changed": False, "batch_id": batch_id, "delivery_deferral": existing}
        raise BatchStateError(f"batch {batch_id!r} already carries a different delivery deferral; refusing to rewrite it")
    batch["delivery_deferral"] = validated
    return {"changed": True, "batch_id": batch_id, "delivery_deferral": validated, "recorded": True}


def record_delivery_deferral(
    state: dict[str, Any],
    batch_id: str,
    *,
    status: str,
    reason: str,
    recorded_at: str,
) -> dict[str, Any]:
    """Mark a landed base record unreconcilable without inventing delivery evidence (idempotent)."""
    return _apply_transition(
        state,
        lambda working: _record_delivery_deferral_impl(working, batch_id, status, reason, recorded_at),
    )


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
    for artefact in working.get("artefacts", {}).values():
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
    for value in (batch.get("landing_commit"), batch.get("batch_head")):
        if isinstance(value, str) and value and value not in candidates:
            candidates.append(value)
    for source in _included_sources_from(batch.get("sources", [])):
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
    for value in (batch.get("landing_commit"), batch.get("batch_head")):
        if isinstance(value, str) and value and value in landed_commits:
            return landed_commits[value]
    return None


def _observed_source_landings(batch: Mapping[str, Any], landed_commits: Mapping[str, str]) -> dict[int, str]:
    observed: dict[int, str] = {}
    for source in _included_sources_from(batch.get("sources", [])):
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
        if source["state"] == SOURCE_RELEASED:
            continue
        source["state"] = SOURCE_LANDED


def _mark_batch_partially_landed(batch: dict[str, Any], landing_commit: str, landed_numbers: set[int]) -> None:
    _require_sha(landing_commit, "landed_commits value")
    missing = sorted(int(source["number"]) for source in batch["sources"] if source["state"] != SOURCE_RELEASED and int(source["number"]) not in landed_numbers)
    batch["status"] = BATCH_PARTIALLY_LANDED
    batch["landing_commit"] = landing_commit
    batch["reason"] = f"reconcile: observed partial landing of PR(s) {sorted(landed_numbers)}; released PR(s) {missing}"[:MAX_REASON_LENGTH]
    for source in batch["sources"]:
        number = int(source["number"])
        if source["state"] == SOURCE_RELEASED:
            continue
        source["state"] = SOURCE_LANDED if number in landed_numbers else SOURCE_RELEASED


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
    if status == BATCH_PARTITIONED:
        return "partitioned", False
    if status == BATCH_PARKED:
        observed_landing = _observed_batch_landing(batch, landed_commits)
        observed_sources = _observed_source_landings(batch, landed_commits)
        if observed_landing is not None or observed_sources:
            raise BatchStateError(f"batch {batch_id!r} is parked but a candidate commit is observed landed; conflicting state")
        return "parked", False
    observed_landing = _observed_batch_landing(batch, landed_commits)
    observed_sources = _observed_source_landings(batch, landed_commits)
    if observed_landing is not None:
        _mark_batch_landed(batch, observed_landing)
        return "landed", True
    if observed_sources:
        landing_commit = [observed_sources[source["number"]] for source in _included_sources_from(batch["sources"]) if source["number"] in observed_sources][-1]
        landed_numbers = set(observed_sources)
        included_numbers = {int(source["number"]) for source in _included_sources_from(batch["sources"])}
        if landed_numbers == included_numbers:
            _mark_batch_landed(batch, landing_commit)
            return "landed", True
        _mark_batch_partially_landed(batch, landing_commit, landed_numbers)
        return "landed", True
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
    partitioned: list[str] = []
    aborted: list[str] = []
    buckets = {"landed": landed, "uncertain": uncertain, "active": active, "parked": parked, "partitioned": partitioned, "aborted": aborted}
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
        "partitioned": partitioned,
        "aborted": aborted,
    }


def reconcile_state(
    state: dict[str, Any],
    *,
    landed_commits: Mapping[str, str],
    live_batch_ids: Iterable[str] = (),
) -> dict[str, Any]:
    """Reconcile active/uncertain/landed batches on restart.

    ``landed_commits`` maps a recorded commit (batch head, landing commit or
    source/squash commit) to the landing commit observed on main. Any active
    batch not in ``live_batch_ids`` without landing evidence becomes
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
        if not _holds_source_reservation(batch):
            continue
        for source in batch["sources"]:
            if source["state"] == SOURCE_RELEASED:
                continue
            if number is not None and source["number"] == number:
                return f"PR #{number} is reserved by batch {batch_id!r} ({batch['status']})"
            if head_sha is not None and source["head_sha"] == head_sha:
                return f"revision {head_sha} is reserved by batch {batch_id!r} ({batch['status']})"
    return None


def parked_revision_reason(manifest: Mapping[str, Any], *, number: int | None = None, head_sha: str | None = None) -> str | None:
    """Return why this revision is parked by failure isolation, or None.

    A parked revision is never re-admitted unchanged. A newer head SHA on the
    same source PR is new work: when ``head_sha`` is supplied only the exact
    revision matches. When the revision is unknown (no ``head_sha`` supplied)
    the source PR number fails closed.
    """
    validate_manifest(dict(manifest))
    if head_sha is not None:
        _require_sha(head_sha, "head_sha")
    for batch_id, batch in manifest["batches"].items():
        for source in batch["sources"]:
            if source["state"] != SOURCE_PARKED:
                continue
            if head_sha is not None and source["head_sha"] == head_sha:
                return f"revision {head_sha} is parked by batch {batch_id!r}; only a new revision is eligible for re-admission"
            if head_sha is None and number is not None and source["number"] == number:
                return f"PR #{number} carries a parked revision in batch {batch_id!r}; a new head SHA is required for re-admission"
    return None


def _batch_is_unresolved(batch: Mapping[str, Any]) -> bool:
    """True when the batch still holds source reservations reconcile can resolve.

    An isolation-parked batch is terminal for reconciliation: its sources are
    parked (not reserved), and ``parked_revision_reason`` keeps the exact parked
    revisions excluded from re-admission without forcing a train run every tick.
    A generic parked batch (no isolation record) still holds its PR-number
    reservations until a confirmed abort, so it stays unresolved.
    """
    if batch["status"] not in UNRESOLVED_BATCH_STATUSES:
        return False
    return _holds_source_reservation(batch)


def has_unresolved_batches(manifest: Mapping[str, Any]) -> bool:
    """True when the manifest holds any batch holding live reservations.

    These are the batches reconcile or a confirmed abort can still resolve
    (mark landed, uncertain or release after a confirmed abort); the
    eligibility gate forces the train to run while any exist so reconciliation
    cannot be starved by the very reservations it is meant to observe or
    release. An isolation-parked batch is excluded: it releases healthy
    revisions and only parks exact revisions, which stay excluded by
    ``parked_revision_reason`` without blocking every eligibility tick.
    """
    return any(_batch_is_unresolved(batch) for batch in manifest["batches"].values())


def _artefact_exclusion_reason(
    state: Mapping[str, Any],
    *,
    number: int | None,
    head_sha: str | None,
) -> str | None:
    for artefact in state["artefacts"].values():
        if number is not None and artefact["number"] == number:
            return f"batch-artefact PR #{number} ({artefact['status']}); never a train source"
        if head_sha and artefact["head_sha"] == head_sha:
            return f"batch-artefact revision {head_sha} (PR #{artefact['number']} {artefact['status']})"
    return None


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
    artefact_reason = _artefact_exclusion_reason(state, number=number, head_sha=head_sha)
    if artefact_reason is not None:
        return artefact_reason
    landed = landed_revision_reason(state, number=number, head_sha=head_sha or None)
    if landed is not None:
        return landed
    reserved = reserved_source_reason(state, number=number, head_sha=head_sha or None)
    if reserved is not None:
        return reserved
    return parked_revision_reason(state, number=number, head_sha=head_sha or None)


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


def load_or_fetch_state(
    state_path: str | Path,
    ref_path: str | Path,
    *,
    repo_root: str | Path,
    remote: str = "origin",
    branch: str = STATE_BRANCH_NAME,
    path_in_branch: str = STATE_BRANCH_FILE,
) -> tuple[dict[str, Any], str]:
    """Return the local durable state + state-branch ref, fetching when absent."""
    return _ensure_state_local(
        state_path,
        ref_path,
        repo_root=Path(repo_root).resolve(),
        remote=remote,
        branch=branch,
        path_in_branch=path_in_branch,
    )


def apply_state_transition(
    state_path: str | Path,
    ref_path: str | Path,
    *,
    repo_root: str | Path,
    remote: str = "origin",
    branch: str = STATE_BRANCH_NAME,
    path_in_branch: str = STATE_BRANCH_FILE,
    operation: Callable[[dict[str, Any]], dict[str, Any]],
    message: str,
) -> tuple[dict[str, Any], dict[str, Any], str]:
    """Apply one transition under the file lock and push it with a lease.

    Mirrors the CLI's simple-transition path: fetch local state, validate under
    the lock, persist and push only when ``operation`` reports a change.
    Returns ``(manifest, result, state_ref)``.
    """
    root = Path(repo_root).resolve()
    manifest, ref = _ensure_state_local(
        state_path,
        ref_path,
        repo_root=root,
        remote=remote,
        branch=branch,
        path_in_branch=path_in_branch,
    )
    with FileLock(_lock_path_for(state_path)):
        manifest = load_manifest(state_path)
        result = operation(manifest)
        new_ref = ref
        if result.get("changed"):
            new_ref = write_state_to_git(
                root,
                remote=remote,
                branch=branch,
                path_in_branch=path_in_branch,
                manifest=manifest,
                expected_ref=ref,
                message=message,
            )
            # Persist the local mirror only after the remote state push
            # succeeded: a failed push/lease must leave the local manifest and
            # ref agreeing with the durable remote so a retry can recover.
            _save_state_and_ref(state_path, ref_path, manifest, new_ref)
    return manifest, result, new_ref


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


def _commit_patch_id(root: Path, commit: str, cache: dict[str, str | None]) -> str | None:
    """Return the stable patch-id of a commit's diff (None for an empty diff)."""
    if commit in cache:
        return cache[commit]
    show = _run_git(root, ["show", "--format=", "--binary", "--no-color", commit])
    if show.returncode != 0:
        detail = show.stderr.decode("utf-8", errors="replace").strip()[:300]
        raise BatchStateError(f"could not read commit {commit!r} for squash-landing observation: {detail}")
    if not show.stdout.strip():
        cache[commit] = None
        return None
    patch = _run_git(root, ["patch-id", "--stable"], input_bytes=show.stdout)
    text = _git_stdout_text(patch, f"git patch-id for {commit}")
    patch_id = text.split()[0] if text else None
    cache[commit] = patch_id
    return patch_id


def _landed_patch_ids(
    root: Path,
    base_sha: str,
    main_sha: str,
    cache: dict[str, dict[str, str]],
    patch_id_cache: dict[str, str | None],
) -> dict[str, str]:
    """Map the patch-id of every commit in ``base_sha..main_sha`` to that commit."""
    key = f"{base_sha}..{main_sha}"
    cached = cache.get(key)
    if cached is not None:
        return cached
    rev = _run_git(root, ["rev-list", "--reverse", "--no-merges", f"{base_sha}..{main_sha}"])
    output = _git_stdout_text(rev, f"git rev-list {base_sha}..{main_sha}")
    by_patch: dict[str, str] = {}
    for line in output.splitlines():
        sha = line.strip()
        if not sha:
            continue
        sha = _require_sha(sha, "landed main commit SHA")
        patch_id = _commit_patch_id(root, sha, patch_id_cache)
        if patch_id is not None:
            by_patch.setdefault(patch_id, sha)
    cache[key] = by_patch
    return by_patch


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


def _observe_squash_landings(
    root: Path,
    batch: Mapping[str, Any],
    main_sha: str,
    patch_cache: dict[str, dict[str, str]],
    patch_id_cache: dict[str, str | None],
) -> dict[str, str]:
    """Match each recorded source squash commit to a landed commit by patch-id.

    The merge job lands each source with ``gh pr merge --squash``, which creates
    a new commit on main for the same diff the recorded train-branch squash
    commit carries. Only the recorded ``squash_commit`` is matched (by stable
    patch-id), never a commit subject or an unrecorded source head SHA, so a
    moved PR head that later merged can never mark the old reserved revision
    landed.
    """
    base_sha = _resolve_commit(root, batch["base_sha"])
    if base_sha is None:
        raise BatchStateError(f"could not resolve batch base_sha {batch['base_sha']!r} for landing observation")
    landed_by_patch = _landed_patch_ids(root, base_sha, main_sha, patch_cache, patch_id_cache)
    observed: dict[str, str] = {}
    for source in _included_sources_from(batch["sources"]):
        squash_commit = source.get("squash_commit")
        if not isinstance(squash_commit, str) or not squash_commit:
            continue
        if _resolve_commit(root, squash_commit) is None:
            continue
        patch_id = _commit_patch_id(root, squash_commit, patch_id_cache)
        if patch_id is None:
            continue
        landing_sha = landed_by_patch.get(patch_id)
        if landing_sha is not None:
            observed[squash_commit] = landing_sha
    return observed


def observe_landed_commits(
    repo_root: str | Path,
    manifest: Mapping[str, Any],
    *,
    main_ref: str = DEFAULT_MAIN_REF,
) -> dict[str, str]:
    """Map recorded batch commits that are observed on main to the landing commit.

    The merge queue lands each source PR with ``gh pr merge --squash``, which
    creates a fresh commit on main for the diff of the source's recorded squash
    commit; the train's composed commits are never ancestors of main in that
    flow. Both the patch-id squash observation of recorded squash commits and
    the ancestry observation (for a direct train merge) are returned.
    """
    root = Path(repo_root).resolve()
    main_sha = _resolve_landed_main_sha(root, main_ref)
    landed: dict[str, str] = {}
    patch_cache: dict[str, dict[str, str]] = {}
    patch_id_cache: dict[str, str | None] = {}
    for batch in manifest["batches"].values():
        if batch["status"] not in UNRESOLVED_BATCH_STATUSES:
            continue
        landed.update(_observe_ancestry_landings(root, batch, main_sha))
        for candidate, landing_sha in _observe_squash_landings(root, batch, main_sha, patch_cache, patch_id_cache).items():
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
    seen: set[int] = set()
    for token in re.split(r"[\s,]+", raw.strip()):
        if not token:
            continue
        if not re.fullmatch(r"\d+", token):
            raise BatchStateError(f"merged PR list contains a non-numeric token {token!r}")
        number = int(token)
        if number < 1:
            raise BatchStateError(f"merged PR list contains a non-positive number {token!r}")
        if number in seen:
            raise BatchStateError(f"merged PR list contains duplicate PR #{number}")
        seen.add(number)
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
    print(f"batch_state: reconciled landed={result['landed']} uncertain={result['uncertain']} active={result['active']} aborted={result['aborted']} revision={manifest['revision']}")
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
        merged_list = _normalise_build_merged_prs(train_state.get("merged_prs"), args.batch_id, source_numbers) if train_state is not None else [int(source["number"]) for source in batch["sources"]]
        found = _parse_squash_commits_from_log(repo_root, batch["base_sha"], batch_head, source_numbers)
        merged_set = set(merged_list)
        missing = sorted(merged_set - set(found))
        if missing:
            raise BatchStateError(f"could not find a squash commit on the train branch for merged PR(s) {missing}")
        # Record squash commits only for the merged (included) sources; a
        # source excluded by the build (migration collision or no_changes) is
        # recorded RELEASED with no squash commit.
        squash_commits = {number: found[number] for number in merged_list if number in found}
        result_squash = record_build_sources(manifest, args.batch_id, merged_prs=merged_list, squash_commits=squash_commits)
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
    print(f"batch_state: recorded build head={batch_head} squash_commits={result_squash.get('recorded', 0)} excluded={result_squash.get('excluded', [])} changed={changed}")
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
            included_numbers = set(included_source_numbers(batch))
            batch_merged = batch_numbers & merged
            if not batch_merged:
                result = abort_batch(
                    manifest,
                    args.batch_id,
                    confirmed=True,
                    reason=f"confirmed non-landing: none of {sorted(batch_numbers)} present in merged set {sorted(merged)}",
                )
                message = f"batch_state: confirmed non-landing abort of {args.batch_id}"
            else:
                excluded_merged = sorted(batch_merged - included_numbers)
                if excluded_merged:
                    raise BatchStateError(f"merged PR(s) {excluded_merged} are excluded/released sources of batch {args.batch_id!r}; refusing to record them as landed")
                if batch_merged != included_numbers:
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


def _cmd_record_isolation(args: argparse.Namespace) -> int:
    isolation = parse_bounded_json(args.isolation, label="isolation result")
    if not isinstance(isolation, dict):
        raise ManifestInvalidError("isolation result must be a JSON object")
    result = _run_simple_transition(
        args,
        lambda manifest: record_batch_isolation(manifest, args.batch_id, isolation=isolation),
        message=f"batch_state: record failure isolation for {args.batch_id}",
    )
    print(f"batch_state: isolation batch={args.batch_id} status={result.get('status')} parked={result.get('parked_count', 0)} released={result.get('released_count', 0)} changed={bool(result.get('changed'))}")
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

    isolation_parser = sub.add_parser("record-isolation", help="Record a failure-isolation outcome: park broken/unresolved revisions, release healthy ones")
    _add_state_args(isolation_parser)
    isolation_parser.add_argument("--batch-id", required=True)
    isolation_parser.add_argument("--isolation", required=True, help="concluded isolation result JSON file")
    isolation_parser.set_defaults(func=_cmd_record_isolation)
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
