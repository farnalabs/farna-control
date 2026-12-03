"""Confidence thresholding and human fallback for issue triage (FAR-2938).

This module is the single source of truth for the deterministic half of triage:
what a triage classification is allowed to apply on its own, what always waits
for a human, and how a run records the confidence it observed together with the
threshold that was in force.

The contract (FAR-2938 acceptance):

* at or above the threshold, the classification may apply **labels and a triage
  comment** automatically;
* **assignment and priority ALWAYS wait for a human** — never auto-applied at
  any confidence;
* below the threshold (and when the model returns no usable confidence),
  **nothing is applied** and the run routes to a human for everything,
  labels included;
* every recorded run carries the observed confidence and the threshold that was
  in force, so the fallback rate can be computed and a customer can justify
  lowering the threshold with evidence.

The threshold is configuration, defaulting to ``0.7``. It is resolved from the
run's configuration mapping (``confidence_threshold`` at the top level, or under
a ``triage`` mapping), which is where a triage entry's ``default_config`` value
lands.

Recording home
--------------
The per-run record is attached to the run's existing ``run_classification``
JSONB column under a namespaced ``triage`` key (never replacing the run-outcome
classification keys). This keeps the change migration-free: ``run_classification``
already exists and is written atomically with terminalization. See
``farna.core.pipeline_engine.classify`` for the write site.

The pure functions here are DB-free and unit-testable; only
``query_fallback_rate`` touches the database and imports the ORM lazily.
"""

from __future__ import annotations

import math
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final, cast

DEFAULT_TRIAGE_CONFIDENCE_THRESHOLD: Final[float] = 0.7
"""Default triage confidence threshold when no configuration is supplied."""

TRIAGE_CONFIDENCE_THRESHOLD_KEY: Final[str] = "confidence_threshold"
"""The configuration key that carries the threshold (top level or under ``triage``)."""

TRIAGE_CONFIG_KEY: Final[str] = "triage"
"""Optional nested configuration mapping the threshold may live under."""

TRIAGE_RECORD_KEY: Final[str] = "triage"
"""The key the per-run triage record occupies inside ``runs.run_classification``."""

#: Fields that ALWAYS wait for a human, at every confidence. Assignment and
#: priority are consequential routing decisions, not model judgements; the
#: ticket pins them as human-owned.
TRIAGE_HUMAN_FIELDS: Final[tuple[str, ...]] = ("assignment", "priority")

#: Maximum number of labels/comment characters a single decision may carry, so
#: a malformed model return cannot produce an unbounded recorded payload.
_MAX_LABELS: Final[int] = 50
_MAX_COMMENT_CHARS: Final[int] = 2000

REASON_ABOVE_THRESHOLD: Final[str] = "above_threshold"
REASON_BELOW_THRESHOLD: Final[str] = "below_threshold"
REASON_MISSING_CONFIDENCE: Final[str] = "missing_confidence"


def _as_probability(value: Any) -> float | None:
    """Return *value* as a float in ``[0, 1]``, or ``None`` when unusable.

    Accepts int/float (bools are rejected — ``True`` is not a confidence) and
    numeric strings (models sometimes quote numbers). Out-of-range, non-finite
    and non-numeric values are unusable.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        try:
            value = float(value.strip())
        except (TypeError, ValueError):
            return None
    if not isinstance(value, int | float):
        return None
    number = float(value)
    if not math.isfinite(number):
        return None
    if number < 0.0 or number > 1.0:
        return None
    return number


def extract_confidence(report: Mapping[str, Any] | None) -> float | None:
    """The model's observed confidence, or ``None`` when absent/unusable."""
    if not isinstance(report, Mapping):
        return None
    return _as_probability(report.get("confidence"))


def _raw_confidence_threshold(config: Mapping[str, Any]) -> Any:
    """The supplied threshold value, or ``None`` when none is configured.

    Reads ``confidence_threshold`` at the top level, falling back to the same
    key inside a ``triage`` mapping. ``None`` means "not supplied" (an absent
    key, or an explicit ``None``), matching the historical contract; a
    present-but-unusable number is returned as-is for the caller to validate.
    This is the ONE presence check, so :func:`resolve_confidence_threshold` and
    :func:`coerce_confidence_threshold` cannot disagree on what "configured"
    means.
    """
    raw = config.get(TRIAGE_CONFIDENCE_THRESHOLD_KEY)
    if raw is None:
        nested = config.get(TRIAGE_CONFIG_KEY)
        if isinstance(nested, Mapping):
            raw = nested.get(TRIAGE_CONFIDENCE_THRESHOLD_KEY)
    return raw


def resolve_confidence_threshold(config: Mapping[str, Any] | None) -> float:
    """Resolve the effective threshold from a configuration mapping.

    Reads ``confidence_threshold`` at the top level, falling back to the same key
    inside a ``triage`` mapping. An absent value yields the ``0.7`` default.

    A PRESENT but unusable value raises ``ValueError`` — an invalid threshold is
    an operator/config defect, and silently using a different number than the
    one configured would make the recorded evidence wrong. Callers that must
    never raise (the terminalization recording hook) use
    :func:`coerce_confidence_threshold`.
    """
    if not isinstance(config, Mapping):
        return DEFAULT_TRIAGE_CONFIDENCE_THRESHOLD
    raw = _raw_confidence_threshold(config)
    if raw is None:
        return DEFAULT_TRIAGE_CONFIDENCE_THRESHOLD
    resolved = _as_probability(raw)
    if resolved is None:
        raise ValueError(f"{TRIAGE_CONFIDENCE_THRESHOLD_KEY} must be a number between 0 and 1, got {raw!r}")
    return resolved


def coerce_confidence_threshold(config: Mapping[str, Any] | None) -> tuple[float, str]:
    """Best-effort threshold resolution for a path that must never raise.

    Returns ``(threshold, source)`` where ``source`` is ``"configured"``,
    ``"default"``, or ``"default_invalid_config"`` (a present-but-unusable
    value). The invalid case fails safe to the default while still being
    distinguishable in the recorded record.

    An **absent** key is labelled ``"default"``, never ``"configured"``: the
    default value was used because nothing was supplied, and recording it as
    configured evidence would misstate what an operator set.
    """
    if not isinstance(config, Mapping):
        return DEFAULT_TRIAGE_CONFIDENCE_THRESHOLD, "default"
    try:
        threshold = resolve_confidence_threshold(config)
    except ValueError:
        return DEFAULT_TRIAGE_CONFIDENCE_THRESHOLD, "default_invalid_config"
    source = "default" if _raw_confidence_threshold(config) is None else "configured"
    return threshold, source


def _extract_labels(report: Mapping[str, Any]) -> tuple[str, ...]:
    """The report's suggested labels, deduplicated, in first-seen order."""
    raw = report.get("suggested_labels")
    if not isinstance(raw, list | tuple):
        return ()
    labels: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str):
            continue
        label = item.strip()
        if not label or label in seen:
            continue
        seen.add(label)
        labels.append(label)
        if len(labels) >= _MAX_LABELS:
            break
    return tuple(labels)


def _build_comment(report: Mapping[str, Any], labels: tuple[str, ...], confidence: float) -> str:
    """A deterministic triage comment for the auto-apply path.

    Never calls a model: it composes the agent's own summary/category into a
    bounded comment, so the comment content is replayable alongside the record.
    """
    category = report.get("category")
    summary = report.get("summary")
    parts: list[str] = []
    if isinstance(category, str) and category.strip():
        parts.append(f"Triaged as {category.strip()} with confidence {confidence:.2f}.")
    else:
        parts.append(f"Triaged with confidence {confidence:.2f}.")
    if isinstance(summary, str) and summary.strip():
        parts.append(summary.strip())
    if labels:
        parts.append("Suggested labels: " + ", ".join(labels) + ".")
    parts.append("Assignment and priority are left for a human to confirm.")
    comment = " ".join(parts)
    return comment[:_MAX_COMMENT_CHARS]


@dataclass(frozen=True)
class TriageDecision:
    """The deterministic outcome of evaluating one triage classification.

    ``auto_apply`` is True only at or above the threshold with a usable confidence, in
    which case ``labels`` and ``comment`` may be applied. ``requires_human`` is
    True in every other case, and ``human_fields`` is ALWAYS
    :data:`TRIAGE_HUMAN_FIELDS` — assignment and priority are never auto-applied.
    """

    confidence: float | None
    threshold: float
    auto_apply: bool
    requires_human: bool
    reason: str
    labels: tuple[str, ...] = ()
    comment: str | None = None
    human_fields: tuple[str, ...] = TRIAGE_HUMAN_FIELDS

    def to_record(self) -> TriageRecord:
        return TriageRecord(
            confidence=self.confidence,
            threshold=self.threshold,
            auto_applied=self.auto_apply,
            requires_human=self.requires_human,
            reason=self.reason,
            labels=self.labels,
            human_fields=self.human_fields,
        )


@dataclass(frozen=True)
class TriageRecord:
    """The persisted per-run triage evidence stored under ``run_classification``.

    ``threshold_source`` states where the threshold came from:
    ``"run_input"`` / ``"node_config"`` (the apply node's provenance) or
    ``"default"`` / ``"configured"`` / ``"default_invalid_config"`` (the
    terminalization recomputation's provenance when no apply record exists).
    """

    confidence: float | None
    threshold: float
    auto_applied: bool
    requires_human: bool
    reason: str
    labels: tuple[str, ...]
    human_fields: tuple[str, ...]
    threshold_source: str = "configured"

    def to_dict(self) -> dict[str, Any]:
        return {
            "confidence": self.confidence,
            "threshold": self.threshold,
            "auto_applied": self.auto_applied,
            "requires_human": self.requires_human,
            "reason": self.reason,
            "labels": list(self.labels),
            "human_fields": list(self.human_fields),
            "threshold_source": self.threshold_source,
        }


@dataclass(frozen=True)
class FallbackRate:
    """Fallback-rate evidence over a period of recorded triage runs.

    ``truncated`` is True when the scan hit its row cap, so the counts are a
    lower bound rather than a complete window — a consumer must not present a
    truncated aggregate as the exact rate.
    """

    total: int
    fallbacks: int
    auto_applied: int
    rate: float | None
    truncated: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "total": self.total,
            "fallbacks": self.fallbacks,
            "auto_applied": self.auto_applied,
            "rate": self.rate,
            "truncated": self.truncated,
        }


def evaluate_triage(
    report: Mapping[str, Any] | None,
    *,
    threshold: float,
) -> TriageDecision:
    """Decide what a triage classification may apply, given *threshold*.

    * confidence missing/unusable → fall back for everything
      (``reason="missing_confidence"``), apply nothing;
    * confidence >= threshold → auto-apply labels + comment
      (``reason="above_threshold"``);
    * confidence < threshold → fall back for everything
      (``reason="below_threshold"``), apply nothing.

    In all three outcomes assignment and priority remain human-owned.
    """
    confidence = extract_confidence(report)
    if confidence is None:
        return TriageDecision(
            confidence=None,
            threshold=threshold,
            auto_apply=False,
            requires_human=True,
            reason=REASON_MISSING_CONFIDENCE,
        )
    if confidence >= threshold:
        labels = _extract_labels(report) if isinstance(report, Mapping) else ()
        return TriageDecision(
            confidence=confidence,
            threshold=threshold,
            auto_apply=True,
            requires_human=False,
            reason=REASON_ABOVE_THRESHOLD,
            labels=labels,
            comment=_build_comment(report, labels, confidence) if isinstance(report, Mapping) else None,
        )
    return TriageDecision(
        confidence=confidence,
        threshold=threshold,
        auto_apply=False,
        requires_human=True,
        reason=REASON_BELOW_THRESHOLD,
    )


def record_from_mapping(value: Any) -> TriageRecord | None:
    """Reconstruct a :class:`TriageRecord` from its persisted dict, or ``None``.

    The apply node writes the authoritative record (including the threshold it
    actually used) onto its output; terminalization must reuse that record rather
    than recompute a different one from the run input. A malformed mapping is
    rejected (returns ``None``) so a partial/foreign payload can never be trusted
    as a decision.
    """
    if not isinstance(value, Mapping):
        return None
    threshold = _as_probability(value.get("threshold"))
    if threshold is None:
        return None
    raw_confidence = value.get("confidence")
    confidence = None if raw_confidence is None else _as_probability(raw_confidence)
    if raw_confidence is not None and confidence is None:
        return None
    auto_applied = value.get("auto_applied")
    requires_human = value.get("requires_human")
    reason = value.get("reason")
    if not isinstance(auto_applied, bool) or not isinstance(requires_human, bool):
        return None
    if not isinstance(reason, str):
        return None
    labels_raw = value.get("labels", [])
    labels = tuple(str(item) for item in labels_raw) if isinstance(labels_raw, list | tuple) else ()
    human_raw = value.get("human_fields", TRIAGE_HUMAN_FIELDS)
    human_fields = tuple(str(item) for item in human_raw) if isinstance(human_raw, list | tuple) else TRIAGE_HUMAN_FIELDS
    source = value.get("threshold_source", "configured")
    return TriageRecord(
        confidence=confidence,
        threshold=threshold,
        auto_applied=auto_applied,
        requires_human=requires_human,
        reason=reason,
        labels=labels,
        human_fields=human_fields,
        threshold_source=source if isinstance(source, str) else "configured",
    )


def _looks_like_triage_report(value: Any) -> bool:
    """A raw node return that carries the documented triage contract.

    A return qualifies when it carries a usable ``confidence`` plus one of the
    identifying triage fields (``suggested_labels`` or ``category``). The latter
    distinguishes a raw agent report from any other node output that happens to
    carry a ``confidence`` key. The apply node's embedded record is handled
    separately by :func:`find_triage_report`, which prefers it across all nodes.
    """
    if not isinstance(value, Mapping):
        return False
    if extract_confidence(value) is None:
        return False
    return "suggested_labels" in value or "category" in value


def _embedded_record_owner(value: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """Return the mapping that carries a well-formed embedded triage record.

    Scoped to ONE node return (top level, or a single nested ``output``
    envelope), so :func:`find_triage_report` can prefer the apply node's
    authoritative record over a raw agent report anywhere in the outputs.
    """
    if record_from_mapping(value.get(TRIAGE_RECORD_KEY)) is not None:
        return value
    nested = value.get("output")
    if isinstance(nested, Mapping) and record_from_mapping(nested.get(TRIAGE_RECORD_KEY)) is not None:
        return nested
    return None


def find_triage_report(outputs: Mapping[str, Any] | None) -> Mapping[str, Any] | None:
    """Find the triage report in a run's per-node outputs, or ``None``.

    Node returns are scanned in sorted node-id order. The apply node's
    authoritative embedded ``triage`` record is preferred ACROSS ALL nodes
    before any raw report is considered: in the shipped graph the
    ``issue-triage-agent`` node sorts before ``triage-apply``, so a single-pass
    first-match scan would return the raw agent report and discard the apply
    node's record (threshold, source and the resources it actually wrote).
    Deterministic (sorted) so a run with more than one candidate resolves the
    same node every time.
    """
    if not isinstance(outputs, Mapping):
        return None
    ordered = [outputs[node_id] for node_id in sorted(outputs, key=str)]
    # First: the apply node's authoritative record, from ANY node.
    for value in ordered:
        if isinstance(value, Mapping):
            owner = _embedded_record_owner(value)
            if owner is not None:
                return owner
    # Then: a raw triage report with no recorded apply evidence.
    for value in ordered:
        if _looks_like_triage_report(value):
            return cast("Mapping[str, Any]", value)
        # A sandbox/agent envelope may nest the contract under ``output``.
        if isinstance(value, Mapping):
            nested = value.get("output")
            if _looks_like_triage_report(nested):
                return cast("Mapping[str, Any]", nested)
    return None


def build_run_triage_record(
    outputs: Mapping[str, Any] | None,
    config: Mapping[str, Any] | None,
) -> TriageRecord | None:
    """Build the per-run record from a run's outputs + configuration, or ``None``.

    Returns ``None`` when the run produced no triage report, so the recording
    hook is a no-op for every non-triage run.
    """
    report = find_triage_report(outputs)
    if report is None:
        return None
    # Prefer the apply node's own record: it carries the threshold that was
    # actually in force and the resources it wrote, so terminalization cannot
    # record a divergent decision.
    embedded = record_from_mapping(report.get(TRIAGE_RECORD_KEY))
    if embedded is not None:
        return embedded
    threshold, source = coerce_confidence_threshold(config)
    recomputed = evaluate_triage(report, threshold=threshold)
    # No apply-node record means nothing was actually written (the apply node
    # failed or did not run), so never claim auto-application from confidence
    # alone: the run fell back to a human for everything. The observed
    # confidence and threshold in force are still recorded as evidence.
    return TriageRecord(
        confidence=recomputed.confidence,
        threshold=recomputed.threshold,
        auto_applied=False,
        requires_human=True,
        reason=recomputed.reason,
        labels=recomputed.labels,
        human_fields=recomputed.human_fields,
        threshold_source=source,
    )


def compute_fallback_rate(records: Iterable[Mapping[str, Any] | None]) -> FallbackRate:
    """Aggregate recorded triage records into a fallback rate.

    Only well-formed records with a boolean ``requires_human`` count; unrecorded
    (``None``) and malformed entries are skipped rather than counted as either
    outcome. ``rate`` is ``None`` when there is no data — never a misleading
    ``0.0``.
    """
    total = 0
    fallbacks = 0
    auto_applied = 0
    for record in records:
        if not isinstance(record, Mapping):
            continue
        requires_human = record.get("requires_human")
        if not isinstance(requires_human, bool):
            continue
        total += 1
        if requires_human:
            fallbacks += 1
        else:
            auto_applied += 1
    rate = (fallbacks / total) if total else None
    return FallbackRate(total=total, fallbacks=fallbacks, auto_applied=auto_applied, rate=rate)


async def query_fallback_rate(
    session: Any,
    *,
    org_id: uuid.UUID,
    date_from: datetime,
    date_to: datetime,
    pipeline_id: uuid.UUID | None = None,
    team_ids: tuple[uuid.UUID, ...] | None = None,
    limit: int = 10_000,
) -> FallbackRate:
    """Query the fallback rate over recorded triage runs in ``[date_from, date_to]``.

    Reads ``runs.run_classification`` for the organisation's runs completed in
    the window, extracts each ``triage`` record and aggregates it with
    :func:`compute_fallback_rate`. Filtering on the JSON payload is deliberately
    done in Python (not a dialect-specific JSON predicate) so this works on the
    Postgres runtime and the SQLite test backend alike, and so the pure
    aggregation stays the one authority.

    ``team_ids`` carries the caller's own team boundary (#1795): ``None`` (org
    admin / unscoped) is unconstrained, while a scoped caller sees only runs
    whose effective owner - ``coalesce(Run.owner_team_id,
    Pipeline.owner_team_id)``, the same source the sibling analytics readers
    use - is one of the caller's teams, plus org-level runs with no owner team.
    The canonical :func:`team_scope_condition` applies the boundary, so a
    team-scoped viewer can never read another team's fallback metric. An empty
    team tuple deliberately degrades to org-level rows only (fail closed).

    **The ``pipelines`` fallback is read TEAM-BLIND.** ``pipelines`` carries
    ``rls_team_isolation``, so a plain caller-facing session (org set only)
    cannot see another team's ``visibility='team'`` pipeline. The outer join
    would then yield NULL, ``coalesce`` would degrade to NULL, and a legacy
    NULL-stamp run would be miscounted as org-level for every team-scoped
    viewer - the FAR-1513 fail-open shape ``api.run_scope`` warns about. The
    scoped read therefore runs inside
    :func:`farna.db.crud.team_scope.team_blind_org_scope` (the same mechanism
    the runs-family resolver uses), so the real pipeline owner is visible while
    the explicit :func:`team_scope_condition` remains the boundary. Legacy
    rows marked ``owner_unresolved IS TRUE`` are admin-only by ADR 070 §4 and
    are excluded from every scoped read, independently of the pipeline read.

    The caller owns the session, the transaction and the RLS context. ``limit``
    bounds the scan; it is a safety cap, not a paginator. The scan fetches one
    row beyond the cap so a window holding exactly ``limit`` rows is NOT
    reported truncated; only a genuinely larger set carries ``truncated=True``
    and a lower-bound count.
    """
    import sqlalchemy as sa
    from sqlalchemy import select

    from farna.core.analytics.builder import team_scope_condition
    from farna.db.crud.team_scope import team_blind_org_scope
    from farna.db.models.pipeline import Pipeline
    from farna.db.models.run import Run

    effective_limit = max(1, limit)
    stmt = select(Run.run_classification).where(
        Run.organisation_id == org_id,
        Run.completed_at.is_not(None),
        Run.completed_at >= date_from,
        Run.completed_at <= date_to,
        Run.run_classification.is_not(None),
    )
    if pipeline_id is not None:
        stmt = stmt.where(Run.pipeline_id == pipeline_id)
    bind: dict[str, Any] = {}
    scoped = team_ids is not None
    if scoped:
        stmt = stmt.where(Run.owner_unresolved.is_not(True))
        stmt = stmt.outerjoin(Pipeline, Pipeline.id == Run.pipeline_id)
        condition = team_scope_condition(
            sa.func.coalesce(Run.owner_team_id, Pipeline.owner_team_id),
            team_ids,
            bind,
        )
        assert condition is not None  # team_ids is not None => a clause is always built
        stmt = stmt.where(condition)
    stmt = stmt.order_by(Run.completed_at.desc()).limit(effective_limit + 1)

    if scoped:
        # Read the pipeline owner team-blind so the coalesce fallback cannot
        # degrade to NULL (and thus to "org-level") when RLS hides the row.
        async with team_blind_org_scope(session, org_id):
            result = await session.execute(stmt, bind)
    else:
        result = await session.execute(stmt, bind)
    scanned = list(result.scalars().all())
    truncated = len(scanned) > effective_limit
    rows = scanned[:effective_limit]
    records: list[Mapping[str, Any] | None] = []
    for classification in rows:
        if isinstance(classification, Mapping):
            records.append(classification.get(TRIAGE_RECORD_KEY))
        else:
            records.append(None)
    rate = compute_fallback_rate(records)
    return FallbackRate(
        total=rate.total,
        fallbacks=rate.fallbacks,
        auto_applied=rate.auto_applied,
        rate=rate.rate,
        truncated=truncated,
    )
