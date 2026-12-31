"""The signed run/delivery record embedded in a single-run evidence pack (FAR-2814).

A single-run pack names its ``run_id`` in the manifest and carries the run's
audit events, but an auditor also needs the run's own outcome/delivery record -
status, timing, cost, error and the delivery determination - verifiable from the
same signed artefact. This module serialises that record to canonical JSON so it
can travel as a manifest-covered ``extra_files`` entry (``run-record.json``).

The record is ``extra_files`` rather than a bespoke section precisely so the
existing offline verifier already covers it: ``verify_evidence_pack`` re-derives
the SHA-256 and size of every path in the signed manifest's ``files`` list and
rejects both a mutated file and an unlisted one. A tampered run record therefore
fails verification exactly like a tampered ``audit-events.ndjson``.

The builder is duck-typed on the ORM row (only ``getattr`` on simple columns) so
it can be unit-tested without a database and never triggers a lazy relationship
load inside the async export path.

Provenance is not hand-written here: the record composes ``run_provenance_fields``
(the single run-provenance serializer, FAR-1565 / ADR-042), so a dispatched run is
typed as ``reported`` in the signed record exactly as on every other run surface
and cannot re-introduce the ``isinstance(str)`` coercion FAR-1566 removed.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime
from decimal import Decimal
from typing import Any

from farna.core.evidence_pack.canonical import canonical_json_bytes
from farna.core.evidence_pack.manifest import RUN_RECORD_FILE
from farna.core.evidence_pack.redaction import scrub_run_record_credentials
from farna.core.governance_posture import serialize_governance_posture
from farna.core.run_field_provenance import canonicalize_run_record_error_code, serialize_run_field_provenance
from farna.core.run_not_proven import build_run_not_proven
from farna.core.run_provenance import run_provenance_fields

# Extracted duplicate string literal (Sonar python:S1192).
_DUP_CREATED_AT = "created_at"

# Extracted duplicate string literal (Sonar python:S1192).
_DUP_TRIGGER_TYPE = "trigger_type"

# Extracted duplicate string literal (Sonar python:S1192).
_DUP_PIPELINE_ID = "pipeline_id"

# Extracted duplicate string literal (Sonar python:S1192).
_DUP_ORGANISATION_ID = "organisation_id"

# Extracted duplicate string literal (Sonar python:S1192).
_DUP_RUN_ID = "run_id"

__all__ = [
    "RUN_RECORD_FILE",
    "RUN_RECORD_VERSION",
    "build_run_record",
    "encode_run_record",
]

#: Schema version of the run-record payload (independent of the pack version).
RUN_RECORD_VERSION = "1"


def _id_or_none(value: Any) -> str | None:
    """A UUID/str identifier rendered as a string, else ``None``."""
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, str):
        return value
    return None


def _str_or_none(value: Any) -> str | None:
    """The value when it is a string, else ``None`` (defensive for test doubles)."""
    return value if isinstance(value, str) else None


def _int_or_none(value: Any) -> int | None:
    """The value when it is an ``int`` (never a ``bool``), else ``None``."""
    if isinstance(value, bool):
        return None
    return value if isinstance(value, int) else None


def _bool_or_none(value: Any) -> bool | None:
    """The value when it is a ``bool``, else ``None``."""
    return value if isinstance(value, bool) else None


def _iso_or_none(value: Any) -> str | None:
    """ISO-8601 for a datetime column value, else ``None``."""
    return value.isoformat() if isinstance(value, datetime) else None


def _decimal_or_none(value: Any) -> str | None:
    """A ``Decimal``/number rendered as a string (lossless), else ``None``."""
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return None


def _json_or_none(value: Any) -> Mapping[str, Any] | list[Any] | None:
    """A JSON-origin column value (``dict``/``list``), else ``None``.

    Anything else (a test double's ``MagicMock``, a stray non-JSON value) is
    dropped rather than serialised, so the record can never carry a value the
    canonical encoder cannot render.
    """
    if isinstance(value, Mapping):
        return dict(value)
    if isinstance(value, list):
        return list(value)
    return None


def build_run_record(
    run: Any,
    *,
    agent_provenance: Mapping[str, Any] | None = None,
    binding_snapshot: Mapping[str, Any] | None = None,
    capture_degraded: bool = False,
    degraded_capture_count: int = 0,
    degraded_capture_classes: Sequence[str] = (),
) -> dict[str, Any]:
    """Build the run/delivery record payload from a run row.

    The fields are the run's identity, outcome, timing, cost, error and — the
    delivery record proper — ``run_classification`` (the FAR-189 determination:
    ``value``, ``reason``, ``delivered_pr_urls``, ``delivery_confidence``,
    ``work_intact`` and the provenance fields written at terminalization).
    ``execution_origin``/``provenance`` come from the shared run-provenance
    serializer (FAR-1565 / ADR-042), never hand-written. Raw node
    outputs/telemetry are deliberately excluded: they are large, potentially
    sensitive, and already represented in the run's audit events. The
    optional ``agent_provenance`` block carries only the bounded, secret-masked
    agent-pin provenance summary (derived pins, observed bootstrap/exit facts
    and masked agent-reported output), never raw node payloads.

    ``binding_snapshot`` is the historical read projection rendered from the
    immutable ``run_binding_snapshots`` rows (SNAP-02) — never a live adapter,
    binding or configuration row — including its snapshot-level identity and
    per-field provenance (SNAP-05). It is included only when the run has a
    minted snapshot; a legacy run with none keeps the historical record shape.

    ``capture_degraded`` is the run's existing capture-degraded state (OBS-03:
    a scrub failure wrote a tombstone and marked the capture row degraded).
    When true the record carries the ``capture_degraded`` marker plus the
    degraded capture count and affected allowlisted classes, so an offline
    reader can see the run record is not complete. It is omitted for an
    ordinary record so the historical signed bytes stay unchanged.
    """
    record: dict[str, Any] = {
        "record_version": RUN_RECORD_VERSION,
        _DUP_RUN_ID: _id_or_none(getattr(run, "id", None)),
        _DUP_ORGANISATION_ID: _id_or_none(getattr(run, _DUP_ORGANISATION_ID, None)),
        "run_number": _int_or_none(getattr(run, "run_number", None)),
        _DUP_PIPELINE_ID: _id_or_none(getattr(run, _DUP_PIPELINE_ID, None)),
        "snapshot_id": _id_or_none(getattr(run, "snapshot_id", None)),
        _DUP_TRIGGER_TYPE: _str_or_none(getattr(run, _DUP_TRIGGER_TYPE, None)),
        **run_provenance_fields(run),
        # FAR-3410 / PROV-04: the same per-field provenance table the API run
        # detail carries, so the signed record preserves class and qualifier.
        "field_provenance": serialize_run_field_provenance(run),
        # FAR-2812: what the run did not cover or verify, composed by the same
        # helper as the run detail API so the two surfaces cannot drift.
        "not_proven": build_run_not_proven(run),
        "governance_posture": serialize_governance_posture(
            run,
            agent_provenance=agent_provenance,
            binding_snapshot=binding_snapshot,
        ),
        "status": _str_or_none(getattr(run, "status", None)),
        _DUP_CREATED_AT: _iso_or_none(getattr(run, _DUP_CREATED_AT, None)),
        "started_at": _iso_or_none(getattr(run, "started_at", None)),
        "completed_at": _iso_or_none(getattr(run, "completed_at", None)),
        "error_code": canonicalize_run_record_error_code(_str_or_none(getattr(run, "error_code", None))),
        "error_detail": _str_or_none(getattr(run, "error_detail", None)),
        "work_intact": _bool_or_none(getattr(run, "work_intact", None)),
        "total_cost_usd": _decimal_or_none(getattr(run, "total_cost_usd", None)),
        "total_tokens": _int_or_none(getattr(run, "total_tokens", None)),
        "owner_team_id": _id_or_none(getattr(run, "owner_team_id", None)),
        "run_classification": _json_or_none(getattr(run, "run_classification", None)),
    }
    if agent_provenance is not None:
        record["agent_provenance"] = dict(agent_provenance)
    if capture_degraded:
        record["capture_degraded"] = True
        record["degraded_capture_count"] = int(degraded_capture_count)
        record["degraded_capture_classes"] = sorted(set(degraded_capture_classes))
    scrubbed, _changed = scrub_run_record_credentials(record)
    rendered_snapshot = _json_or_none(binding_snapshot)
    if rendered_snapshot is not None:
        scrubbed["binding_snapshot"] = rendered_snapshot
    return scrubbed


def encode_run_record(
    run: Any,
    *,
    agent_provenance: Mapping[str, Any] | None = None,
    binding_snapshot: Mapping[str, Any] | None = None,
    capture_degraded: bool = False,
    degraded_capture_count: int = 0,
    degraded_capture_classes: Sequence[str] = (),
) -> bytes:
    """Serialise the run/delivery record to canonical JSON bytes.

    Canonical JSON (sorted keys, compact separators, UTF-8) makes the file
    deterministic for a given row, so the same run always hashes to the same
    manifest digest.
    """
    return canonical_json_bytes(
        build_run_record(
            run,
            agent_provenance=agent_provenance,
            binding_snapshot=binding_snapshot,
            capture_degraded=capture_degraded,
            degraded_capture_count=degraded_capture_count,
            degraded_capture_classes=degraded_capture_classes,
        )
    )
