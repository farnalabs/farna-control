"""Turn a continuous-improvement node's output into dedupe and coverage records.

The engine wraps two kinds of continuous-improvement agent node:

* an **output** node (role ``improve_codebase_output`` / ``bug_hunter_output``)
  whose model output becomes one artefact descriptor. The wrapper fingerprints
  every finding, checks it against the store, suppresses duplicates, records the
  unique findings and forces the artefact kind the entry is allowed to produce.
* a **coverage** node (role ``continuous_improvement_coverage``) whose wrapper
  always writes a coverage row, even when the upstream run found nothing.

Everything here is deterministic and runs inside the node's own session. The
engine wrapper is failure-isolated: a persistence failure logs and never fails a
run whose model work already succeeded.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from farna.core.continuous_improvement import store
from farna.core.continuous_improvement.coverage import CoverageReport, build_coverage_report
from farna.core.continuous_improvement.dedupe import (
    DEFAULT_DEDUPE_POLICY,
    CandidateFinding,
    DedupeDecision,
    DedupePolicy,
    evaluate_dedupe,
)
from farna.core.continuous_improvement.output import (
    ARTEFACT_ISSUE,
    ENTRY_BUG_HUNTER,
    ENTRY_IMPROVE_CODEBASE,
    build_entry_output,
    entry_artefact_kind,
)

if TYPE_CHECKING:  # pragma: no cover - type-only
    from sqlalchemy.ext.asyncio import AsyncSession

#: Node roles the engine recognises. A node with one of these roles gets the
#: deterministic wrapper; every other agent node is untouched.
ROLE_IMPROVE_CODEBASE_OUTPUT = "improve_codebase_output"
ROLE_BUG_HUNTER_OUTPUT = "bug_hunter_output"
ROLE_COVERAGE = "continuous_improvement_coverage"

OUTPUT_ROLES: frozenset[str] = frozenset({ROLE_IMPROVE_CODEBASE_OUTPUT, ROLE_BUG_HUNTER_OUTPUT})
CONTINUOUS_IMPROVEMENT_ROLES: frozenset[str] = OUTPUT_ROLES | {ROLE_COVERAGE}

#: The entry copy promises "at most one finding per run". The scout schema
#: declares ``maxItems: 1`` on ``findings``, but a model can still return more
#: (or two identical findings), so the runtime enforces the cap structurally:
#: at most this many candidates are considered, which also means two identical
#: findings in one output can never both be recorded.
MAX_FINDINGS_PER_RUN = 1

#: What each entry's scout is instructed to inspect. Used as the deterministic
#: fallback scope when the model does not return a ``checked`` list, so a run
#: that found nothing still reports a real, non-empty scope.
DEFAULT_CHECKS: dict[str, tuple[str, ...]] = {
    ENTRY_IMPROVE_CODEBASE: (
        "duplication",
        "complexity hotspots",
        "dead code",
        "missing tests",
        "naming and structure",
    ),
    ENTRY_BUG_HUNTER: (
        "error handling paths",
        "boundary conditions",
        "null and empty inputs",
        "concurrency and ordering",
        "resource cleanup",
    ),
}


def entry_for_role(role: str) -> str:
    """Return the entry a continuous-improvement output role belongs to."""
    if role == ROLE_BUG_HUNTER_OUTPUT:
        return ENTRY_BUG_HUNTER
    if role == ROLE_IMPROVE_CODEBASE_OUTPUT:
        return ENTRY_IMPROVE_CODEBASE
    raise ValueError(f"{role!r} is not a continuous-improvement output role")


def _entry_from_output(output: dict[str, Any]) -> str:
    """Infer the entry from an output's artefact kind, defaulting to improve."""
    if str(output.get("output_kind") or output.get("artefact_kind") or "") == ARTEFACT_ISSUE:
        return ENTRY_BUG_HUNTER
    return ENTRY_IMPROVE_CODEBASE


def extract_finding_dicts(output: dict[str, Any]) -> list[dict[str, Any]]:
    """Return the finding dicts a scout output carries (``findings`` or ``bugs``)."""
    for key in ("findings", "bugs"):
        value = output.get(key)
        if isinstance(value, list):
            return [item for item in value if isinstance(item, dict)]
    return []


def candidate_from_dict(item: dict[str, Any]) -> CandidateFinding | None:
    """Build a :class:`CandidateFinding` from one model finding dict.

    A finding with no path and no title carries no stable identity and is
    skipped rather than fingerprinted as the empty finding.
    """
    path = str(item.get("path") or "").strip()
    title = str(item.get("title") or "").strip()
    if not path and not title:
        return None
    signature = str(item.get("signature") or item.get("rule") or "").strip()
    return CandidateFinding(path=path, title=title, signature=signature)


def _string_list(value: Any) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    return tuple(str(item).strip() for item in value if isinstance(item, str) and item.strip())


def _evidence(output: dict[str, Any], item: dict[str, Any], key: str) -> str | None:
    """Read a bug-hunter evidence field, falling back to the finding item.

    ``SCOUT_OUTPUT_SCHEMA`` declares ``reproduction``, ``failing_test``,
    ``candidate_branch`` and ``candidate_fix`` on each finding item and does
    not require them at the top level, so a schema-valid output may carry the
    evidence only inside ``findings[0]``. Read the top-level value first (the
    prompt asks for it there for the issue descriptor), then the item.
    """
    for source in (output, item):
        value = source.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


@dataclass(frozen=True)
class OutputRecord:
    """The deterministic envelope merged into an output node's result."""

    entry: str
    artefact_kind: str
    findings_found: int
    emitted: int
    suppressed: int
    decisions: tuple[DedupeDecision, ...]

    def to_output(self) -> dict[str, Any]:
        return {
            "output_kind": self.artefact_kind,
            "artefact_kind": self.artefact_kind,
            "findings_found": self.findings_found,
            "emitted": self.emitted,
            "suppressed": self.suppressed,
            "dedupe": [{"reason": decision.reason, "duplicate": decision.duplicate, "matched_ref": decision.matched_ref} for decision in self.decisions],
        }


async def record_output(
    session: AsyncSession,
    *,
    pipeline_id: uuid.UUID,
    run_id: uuid.UUID | None,
    role: str,
    output: dict[str, Any],
    now: datetime | None = None,
    policy: DedupePolicy = DEFAULT_DEDUPE_POLICY,
) -> OutputRecord:
    """Dedupe, record and envelope an output node's findings.

    A duplicate finding is suppressed: it is counted, not recorded, so a second
    run cannot re-open a finding an open artefact or a recent run already
    covers. A unique finding is recorded with the artefact the entry may
    produce (an issue for the bug hunter, a pull request for improve codebase).
    """
    at = now or datetime.now(UTC)
    entry = entry_for_role(role)
    kind = entry_artefact_kind(entry)
    # Pair each candidate with its raw finding item so bug-hunter evidence
    # declared on the item (not just at the top level) is available below.
    # Cap to one finding: the entry promises at most one artefact per run, so
    # a multi-finding output (or two identical findings) records just one.
    paired: list[tuple[dict[str, Any], CandidateFinding]] = []
    for item in extract_finding_dicts(output):
        candidate = candidate_from_dict(item)
        if candidate is not None:
            paired.append((item, candidate))
    candidates = paired[:MAX_FINDINGS_PER_RUN]

    fingerprints = {candidate.fingerprint() for _item, candidate in candidates}
    earliest = at - timedelta(days=max(policy.open_artefact_days, policy.recent_finding_days, 0))
    recorded = await store.load_recorded(session, pipeline_id=pipeline_id, fingerprints=fingerprints, since=earliest)

    emitted = 0
    suppressed = 0
    decisions: list[DedupeDecision] = []
    for item, candidate in candidates:
        decision = evaluate_dedupe(candidate, recorded, now=at, policy=policy)
        decisions.append(decision)
        if decision.duplicate:
            suppressed += 1
            continue
        emitted += 1
        candidate_branch = _evidence(output, item, "candidate_branch")
        artefact_ref = candidate_branch or str(output.get("artefact_ref") or "").strip() or None
        # Record the descriptor the entry is ALLOWED to produce. The model cannot
        # turn a bug hunter into a pull request: the kind comes from the entry.
        build_entry_output(
            entry,
            finding=candidate,
            title=str(output.get("title") or candidate.title or "Continuous improvement finding"),
            body=str(output.get("body") or output.get("summary") or candidate.title or "Continuous improvement finding"),
            artefact_ref=artefact_ref,
            candidate_branch=candidate_branch,
            reproduction=_evidence(output, item, "reproduction"),
            failing_test=_evidence(output, item, "failing_test"),
            candidate_fix=_evidence(output, item, "candidate_fix"),
            requested_kind=kind,
        )
        await store.record_finding(
            session,
            pipeline_id=pipeline_id,
            run_id=run_id,
            entry_slug=entry,
            candidate=candidate,
            artefact_kind=kind,
            artefact_ref=artefact_ref,
            is_open=True,
            created_at=at,
        )

    return OutputRecord(
        entry=entry,
        artefact_kind=kind,
        findings_found=len(candidates),
        emitted=emitted,
        suppressed=suppressed,
        decisions=tuple(decisions),
    )


async def record_coverage(
    session: AsyncSession,
    *,
    pipeline_id: uuid.UUID,
    run_id: uuid.UUID | None,
    upstream_output: dict[str, Any],
    own_output: dict[str, Any],
    now: datetime | None = None,
) -> CoverageReport:
    """Write the coverage row for a run, even when it found nothing.

    The checked scopes are the coverage node's own ``checked`` list when the
    model supplied one, else the scout's, else the entry's deterministic
    default scope. The counts come from the output node's recorded envelope.
    """
    at = now or datetime.now(UTC)
    entry = _entry_from_output(upstream_output)
    checked = _string_list(own_output.get("checked")) or _string_list(upstream_output.get("checked")) or DEFAULT_CHECKS[entry]
    has_envelope = any(key in upstream_output for key in ("findings_found", "emitted", "suppressed"))
    if has_envelope:
        findings_found = int(upstream_output.get("findings_found") or 0)
        emitted = int(upstream_output.get("emitted") or 0)
        suppressed = int(upstream_output.get("suppressed") or 0)
    else:
        # No envelope (the output wrapper did not run): count what the raw
        # output carries. With no suppression information to divide the raw
        # findings into emitted vs suppressed, count them all as emitted so
        # ``emitted + suppressed == findings_found`` holds and the coverage row
        # is still written instead of raising inside the failure-isolated wrapper.
        findings_found = len(extract_finding_dicts(upstream_output))
        emitted = findings_found
        suppressed = 0
    report = build_coverage_report(
        checked=checked,
        findings_found=findings_found,
        emitted=emitted,
        suppressed=suppressed,
    )
    await store.record_coverage(
        session,
        pipeline_id=pipeline_id,
        run_id=run_id,
        entry_slug=entry,
        report=report,
        created_at=at,
    )
    return report
