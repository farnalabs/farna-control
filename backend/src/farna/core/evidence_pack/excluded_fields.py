"""The evidence-pack exclusion inventory, derived from the Run model.

A single-run evidence pack ships a signed ``run-record.json`` built by
:func:`farna.core.evidence_pack.run_record.build_run_record` from a subset of the
run row. Every Run column the record does not export is deliberately omitted
from the record, together with the per-node raw-blob columns that live in the
separate ``run_node_outputs`` store and the derived run-IO projection fields the
run IO endpoint computes. The exclusion manifest must enumerate those real
field names so offline verification can check the omission inventory instead of
repeating placeholder names that occur nowhere in the schema.

The inventory is derived from ``Run.__table__.columns`` rather than hand-listed,
so adding a run column automatically makes it a declared exclusion until the run
record deliberately exports it. The offline verifier cannot import the ORM, so
:data:`farna.core.redaction_vocabulary.PACK_EXCLUDED_FIELDS` carries the same
names and a test pins the two sets equal.
"""

from __future__ import annotations

from collections.abc import Iterable

from farna.db.models.run import Run

__all__ = [
    "PACK_EXCLUDED_FIELDS",
    "PACK_NEVER_EXPORTED_FIELDS",
    "RUN_RECORD_EXPORTED_COLUMNS",
    "RUN_RECORD_NON_COLUMN_EXCLUDED_FIELDS",
    "derive_excluded_fields",
]

#: Run columns the signed ``run-record.json`` exports (directly or by alias).
#: ``id`` is exported as ``run_id``; ``execution_origin`` also backs the derived
#: ``provenance`` key. ``updated_at`` is NOT exported: the record composes
#: ``created_at``/``started_at``/``completed_at`` explicitly.
RUN_RECORD_EXPORTED_COLUMNS: frozenset[str] = frozenset(
    {
        "id",
        "organisation_id",
        "run_number",
        "pipeline_id",
        "snapshot_id",
        "trigger_type",
        "execution_origin",
        "status",
        "created_at",
        "started_at",
        "completed_at",
        "error_code",
        "error_detail",
        "work_intact",
        "total_cost_usd",
        "total_tokens",
        "owner_team_id",
        "run_classification",
    }
)

#: Excluded fields that are not Run ORM columns: the legacy raw-output blob
#: columns (read via raw SQL, never mapped on the ORM) and the derived fields of
#: the run IO projection (``GET /runs/{run_id}/io``), which the evidence pack
#: never carries.
RUN_RECORD_NON_COLUMN_EXCLUDED_FIELDS: frozenset[str] = frozenset(
    {
        "outputs_json",
        "node_telemetry_json",
        "raw_output_markers",
        "node_telemetry",
        "fixture_map",
        "node_labels",
        "stdout_total_length",
        "stderr_total_length",
    }
)


#: The excluded data fields that must not appear as run-data fields in a pack's
#: artefacts (audit-event payloads or the run record outside its
#: ``binding_snapshot`` user-config subtree, at any depth): the legacy
#: raw-output/telemetry columns and the derived run-IO projection fields, which
#: are never exported from any audit event or run record. Every one is also in
#: :data:`PACK_EXCLUDED_FIELDS`. The whole excluded inventory - including
#: ``input_payload`` and the run-level bookkeeping columns - is checked at the
#: TOP LEVEL of ``run-record.json`` (a nested user config key such as
#: ``updated_at`` is not a run-record field). The ``binding_snapshot`` subtree
#: is exempt from the any-depth scan because it carries model-backend
#: ``default_params`` verbatim (for example the stub backend's documented
#: ``fixture_map`` parameter), which is user configuration, not a run column.
PACK_NEVER_EXPORTED_FIELDS: frozenset[str] = RUN_RECORD_NON_COLUMN_EXCLUDED_FIELDS


def derive_excluded_fields(column_names: Iterable[str]) -> tuple[str, ...]:
    """Return the sorted run-record fields deliberately omitted from a pack."""
    return tuple(sorted((set(column_names) - RUN_RECORD_EXPORTED_COLUMNS) | RUN_RECORD_NON_COLUMN_EXCLUDED_FIELDS))


#: The sorted exclusion inventory the exporter writes into the signed manifest.
PACK_EXCLUDED_FIELDS: tuple[str, ...] = derive_excluded_fields(column.name for column in Run.__table__.columns)
