"""Continuous-improvement entries: dedupe, coverage and output discipline.

This package is the deterministic support the two catalogue entries
``improve-codebase`` and ``bug-hunter`` cannot express in a prompt alone
(FAR-2939):

* :mod:`farna.core.continuous_improvement.dedupe` — a stable finding
  fingerprint and the rule that a candidate is a duplicate of an open artefact
  or a recent run.
* :mod:`farna.core.continuous_improvement.coverage` — a coverage record so a
  run that finds nothing still proves what it checked.
* :mod:`farna.core.continuous_improvement.spend` — per-run, daily and monthly
  spend-cap evaluation that reuses the engine's existing refusal codes.
* :mod:`farna.core.continuous_improvement.output` — the entry output contract;
  the bug hunter can only ever emit an issue plus a branch, never a pull
  request.
* :mod:`farna.core.continuous_improvement.runtime` — turns a node's output into
  those records against the store.
* :mod:`farna.core.continuous_improvement.content` — the seeded library content.

The modules are pure (stdlib + dataclasses) except :mod:`runtime` and
:mod:`store`, which are async DB adapters imported lazily by the engine.
"""

from __future__ import annotations

from farna.core.continuous_improvement.coverage import (
    COVERAGE_OUTCOME_DUPLICATE,
    COVERAGE_OUTCOME_FOUND,
    COVERAGE_OUTCOME_NOTHING_FOUND,
    CoverageReport,
    build_coverage_report,
)
from farna.core.continuous_improvement.dedupe import (
    DEDUPE_REASON_OPEN_ARTEFACT,
    DEDUPE_REASON_RECENT_FINDING,
    DEDUPE_REASON_UNIQUE,
    CandidateFinding,
    DedupeDecision,
    DedupePolicy,
    RecordedFinding,
    evaluate_dedupe,
    finding_fingerprint,
)
from farna.core.continuous_improvement.output import (
    ARTEFACT_ISSUE,
    ARTEFACT_PULL_REQUEST,
    BugHunterOutput,
    EntryOutput,
    build_entry_output,
)
from farna.core.continuous_improvement.spend import (
    DAILY_LIMIT_REASON,
    MONTHLY_CIRCUIT_REASON,
    PER_RUN_CEILING_REASON,
    SpendCaps,
    SpendDecision,
    evaluate_spend_caps,
)

__all__ = [
    "ARTEFACT_ISSUE",
    "ARTEFACT_PULL_REQUEST",
    "COVERAGE_OUTCOME_DUPLICATE",
    "COVERAGE_OUTCOME_FOUND",
    "COVERAGE_OUTCOME_NOTHING_FOUND",
    "DAILY_LIMIT_REASON",
    "DEDUPE_REASON_OPEN_ARTEFACT",
    "DEDUPE_REASON_RECENT_FINDING",
    "DEDUPE_REASON_UNIQUE",
    "MONTHLY_CIRCUIT_REASON",
    "PER_RUN_CEILING_REASON",
    "BugHunterOutput",
    "CandidateFinding",
    "CoverageReport",
    "DedupeDecision",
    "DedupePolicy",
    "EntryOutput",
    "RecordedFinding",
    "SpendCaps",
    "SpendDecision",
    "build_coverage_report",
    "build_entry_output",
    "evaluate_dedupe",
    "evaluate_spend_caps",
    "finding_fingerprint",
]
