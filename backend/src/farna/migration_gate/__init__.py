"""Expand-only migration gate: shipped classifier core.

One implementation of the permit/forbid rules, the operation capture, the
upgrade-stop classification and the git release-pair resolution. The
``scripts/migration_gate.py`` CLI, ``scripts/generate_schema_release_stops.py``
and the ``farna-control upgrade preflight`` command all import from here, so an
installed release carries the classifier without the repository scripts.
"""

from __future__ import annotations

from .checkpointer import CHECKPOINTER_MIGRATION_VERSION
from .classifier import (
    _find_contraction,
    _run_upgrade,
    _sql_text,
    classify_file,
    classify_ops,
    classify_raw_sql,
)
from .gitrefs import (
    _BUNDLE_TAG_RE,
    MIGRATIONS_DIR,
    REPO_ROOT,
    _git,
    _tag_version,
    added_migration_files,
    materialise_from_ref,
    release_tags,
    release_versions,
    resolve_base_ref,
    verify_ref,
)
from .model import GateError, RecordedOp, Violation
from .stops import (
    _KIND_SUMMARY,
    StopImpact,
    _kind_for_violation,
    _ordered_kinds,
    _sql_texts,
    classify_stop,
    classify_stop_from_ops,
)

__all__ = [
    "CHECKPOINTER_MIGRATION_VERSION",
    "MIGRATIONS_DIR",
    "REPO_ROOT",
    "_BUNDLE_TAG_RE",
    "_KIND_SUMMARY",
    "GateError",
    "RecordedOp",
    "StopImpact",
    "Violation",
    "_find_contraction",
    "_git",
    "_kind_for_violation",
    "_ordered_kinds",
    "_run_upgrade",
    "_sql_text",
    "_sql_texts",
    "_tag_version",
    "added_migration_files",
    "classify_file",
    "classify_ops",
    "classify_raw_sql",
    "classify_stop",
    "classify_stop_from_ops",
    "materialise_from_ref",
    "release_tags",
    "release_versions",
    "resolve_base_ref",
    "verify_ref",
]
