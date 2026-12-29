"""FAR-3295 conformance: the fleet model is wired to the real production predicates.

The exhaustive model check in ``test_run_admission_fleet_model.py`` proves
properties of the DECLARED machinery. This module proves the model is built on the
REAL thing, not a description of it. See
``docs/architecture/run-admission-fleet-model.md`` (the design record names every
property and its test, and this module names the document; the bidirectional map
is checked by :func:`test_doc_maps_every_property_to_its_test`).

Four conformance parts, per the ticket:

1. **Vocabulary and constants imported from production** —
   :func:`test_vocabulary_and_constants_are_imported_from_production`.
2. **Predicate shape pins** — the queue-expiry guard, the fresh-heartbeat
   carve-out of the marker exclusion, and the resume claim's capacity predicate
   with self-exclusion:
   :func:`test_queue_expiry_predicate_shape`,
   :func:`test_marker_exclusion_keeps_its_fresh_heartbeat_carve_out`,
   :func:`test_resume_claim_keeps_its_capacity_predicate_and_self_exclusion`,
   :func:`test_execute_admission_self_excludes_the_run`.
3. **The writer census** — every writer of ``status='pending'``, the two capacity
   markers, ``claim_token``, ``dispatched_at`` and ``sandbox_dispatch_state`` is
   enumerated and pinned, and the P3 structural guard (no writer produces
   pending + marker + node-started) is asserted:
   the :func:`test_writer_census_*` tests and
   :func:`test_no_writer_produces_pending_marker_and_node_started`.
4. **The bidirectional doc map** —
   :func:`test_doc_maps_every_property_to_its_test`.
"""

from __future__ import annotations

import ast
import inspect
import re
from pathlib import Path
from typing import Final

from farna import lifecycle as lc
from farna.core import run_admission as ra
from farna.core.dispatch import SAQ_QUEUED_JOB_TTL, SAQ_RUN_TIMEOUT, _capacity_deferred, _org_capacity_deferred
from farna.core.dispatch_phases import PHASE_CLAIMED, PHASE_FIRST_NODE_DISPATCHED
from farna.db.crud.run import CAPACITY_MARKERS
from tests.architecture import run_admission_model as m

_REPO_ROOT: Final[Path] = Path(__file__).resolve().parents[3]
_SRC: Final[Path] = _REPO_ROOT / "backend" / "src" / "farna"
_DOC: Final[Path] = _REPO_ROOT / "docs" / "architecture" / "run-admission-fleet-model.md"


# ---------------------------------------------------------------------------
# 1. Vocabulary + constants imported from production.
# ---------------------------------------------------------------------------
def test_vocabulary_and_constants_are_imported_from_production() -> None:
    """The model's vocabularies and bounds ARE the production values (not copies)."""
    # Lifecycle projections.
    assert frozenset(lc.PIPELINE_CAPACITY_STATUSES) == m.PIPELINE_HOLDERS
    assert frozenset(lc.ACTIVE_RUN_STATUSES - lc.QUEUED_STATUSES) == m.ORG_HOLDERS
    assert frozenset(lc.TRIGGER_SLOT_HOLDING_STATUSES) == m.ORG_HOLDERS
    assert lc.STATUS_PENDING == "pending"
    assert lc.STATUS_RUNNING == "running"
    assert m.MARKER_ORG == "o"
    assert m.MARKER_PIPELINE == "p"
    # dispatch_phases + capacity markers + the timer constants the model names.
    assert PHASE_CLAIMED == "claimed"
    assert PHASE_FIRST_NODE_DISPATCHED == "first_node_dispatched"
    assert frozenset({"org_capacity_limited", "pipeline_capacity"}) == CAPACITY_MARKERS
    assert SAQ_QUEUED_JOB_TTL == 3600
    assert SAQ_RUN_TIMEOUT == 7200
    assert ra.TRIGGER_PENDING_SLOT_GRACE_SECONDS == 300
    # The model's two marker codes map to the two production markers.
    assert {m.MARKER_ORG, m.MARKER_PIPELINE} == {"o", "p"}


# ---------------------------------------------------------------------------
# 2. Predicate shape pins.
# ---------------------------------------------------------------------------
def _queue_expiry_block() -> str:
    """The raw queue-expiry SQL text (the ``queue.expired`` supersession)."""
    source = (_SRC / "core" / "pipeline_execution.py").read_text(encoding="utf-8")
    start = source.index("SET status = 'rejected', error_code = 'queue.expired'")
    end = source.index("RETURNING runs.id", start)
    return source[start:end]


def test_queue_expiry_predicate_shape() -> None:
    """The queue supersession still selects pending + a marker + a finite timeout."""
    block = _queue_expiry_block()
    assert "AND runs.status = 'pending' " in block, "the queue expiry must stay guarded on pending"
    assert "AND runs.error_code IN ('org_capacity_limited', 'pipeline_capacity') " in block, "the queue expiry must require a capacity marker"
    assert "AND p.queue_timeout_seconds IS NOT NULL " in block, "the queue expiry must require a finite timeout"
    assert "AND runs.created_at < now() - (p.queue_timeout_seconds * interval '1 second') " in block, "the queue expiry must anchor on created_at (time queued)"
    assert "running" not in block, "the queue supersession must not mention running (a live run is never queued)"


def test_marker_exclusion_keeps_its_fresh_heartbeat_carve_out() -> None:
    """The capacity-marker re-dispatch exclusion keeps its stale/NULL-heartbeat leg."""
    from farna.core.cron_helpers import reconcile_capacity_marker_exclusion

    source = inspect.getsource(reconcile_capacity_marker_exclusion)
    assert 'Run.status == "pending"' in source, "the carve-out is pending-only"
    assert "Run.error_code.in_(capacity_markers)" in source, "the carve-out matches the capacity markers"
    assert "Run.heartbeat_at.is_(None)" in source, "a never-claimed marker row (NULL heartbeat) must be re-dispatchable"
    assert "Run.heartbeat_at < func_now_minus(capacity_redispatch_seconds)" in source, "a stale-heartbeat marker row must be re-dispatchable"


def test_resume_claim_keeps_its_capacity_predicate_and_self_exclusion() -> None:
    """The resume claim's capacity predicate self-excludes the moving run."""
    from farna.core.pipeline_execution import _RESUME_CLAIM_CAPACITY_SQL, _RESUME_CLAIM_UPDATE_SQL

    capacity = _RESUME_CLAIM_CAPACITY_SQL
    assert "r2.id <> runs.id" in capacity, "a resume must never count itself out of capacity"
    assert "r2.status IN (" in capacity, "the capacity predicate must count the holder statuses"
    assert "< (SELECT p.max_concurrent_runs FROM pipelines p WHERE p.id = runs.pipeline_id)" in capacity, "the resume must be admitted against the pipeline cap"
    assert _RESUME_CLAIM_CAPACITY_SQL in _RESUME_CLAIM_UPDATE_SQL.text, "the resume claim UPDATE must embed the capacity predicate"


def test_execute_admission_self_excludes_the_run() -> None:
    """The execute-path capacity checks exclude the run itself (self-credit)."""
    assert "exclude_run_id=run_id" in inspect.getsource(_capacity_deferred)
    assert "exclude_run_id=run_id" in inspect.getsource(_org_capacity_deferred)
    assert "exclude_run_id=run_id" in inspect.getsource(ra.evaluate_gate_claim_admission)


# ---------------------------------------------------------------------------
# 3. Writer census.
# ---------------------------------------------------------------------------
def _docstring_nodes(tree: ast.AST) -> set[int]:
    """The ids of docstring Constant nodes, so prose is never mistaken for a writer."""
    ids: set[int] = set()
    for node in ast.walk(tree):
        body = getattr(node, "body", None)
        if not isinstance(body, list) or not body:
            continue
        first = body[0]
        if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
            ids.add(id(first.value))
    return ids


def _iter_source() -> list[tuple[str, str, ast.Module]]:
    parsed: list[tuple[str, str, ast.Module]] = []
    for path in sorted(_SRC.rglob("*.py")):
        if "migrations" in path.parts:
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        try:
            tree = ast.parse(text)
        except SyntaxError:
            continue
        parsed.append((str(path.relative_to(_SRC).as_posix()), text, tree))
    return parsed


def _segments(path: str, text: str, tree: ast.Module) -> list[str]:
    """Candidate write-bearing fragments: SQL constants, chokepoint calls, pending returns.

    Deliberately narrow (constant SQL + the ``update_run_status`` / ``transition_run``
    chokepoint calls + a ``return "pending", {...}`` shape) so the scan stays fast and
    does not mistake prose for a writer.
    """
    lines = text.splitlines(keepends=True)
    docstrings = _docstring_nodes(tree)
    segments: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings:
            lowered = node.value.lower()
            # Cheap pre-filter: a write fragment must mention one of these SQL/write
            # keywords. Most string constants are short non-SQL; rejecting them here
            # keeps the census fast without weakening any pattern below.
            if "set " in lowered or "update " in lowered or "then '" in lowered or "claim_token" in lowered:
                segments.append(node.value)
        elif isinstance(node, ast.Call):
            func = node.func
            name = func.id if isinstance(func, ast.Name) else (func.attr if isinstance(func, ast.Attribute) else "")
            is_ref_update = isinstance(func, ast.Call) and isinstance(func.func, ast.Name) and func.func.id == "_ref" and bool(func.args) and isinstance(func.args[0], ast.Constant) and func.args[0].value == "update_run_status"
            if name in {"update_run_status", "transition_run"} or is_ref_update:
                segments.append("".join(lines[node.lineno - 1 : node.end_lineno]))
        elif isinstance(node, ast.Return) and isinstance(node.value, ast.Tuple) and node.value.elts and isinstance(node.value.elts[0], ast.Constant) and node.value.elts[0].value == "pending":
            segments.append("".join(lines[node.lineno - 1 : node.end_lineno]))
    return segments


_CANDIDATES: list[tuple[str, str, list[str]]] | None = None


def _all_candidates() -> list[tuple[str, str, list[str]]]:
    global _CANDIDATES
    if _CANDIDATES is None:
        _CANDIDATES = [(relative, text, _segments(relative, text, tree)) for relative, text, tree in _iter_source()]
    return _CANDIDATES


def _field_write_files(patterns: tuple[str, ...], *, text_extra: tuple[str, ...] = ()) -> frozenset[str]:
    """Files with a candidate segment matching any *patterns* (or a raw-text extra)."""
    found: set[str] = set()
    for relative, text, segments in _all_candidates():
        if any(re.search(pattern, segment, re.IGNORECASE) for segment in segments for pattern in patterns) or any(re.search(pattern, text, re.IGNORECASE) for pattern in text_extra):
            found.add(relative)
    return frozenset(found)


#: Pinned writer sets. A new writer is a review event: update the set AND re-check
#: P3 (the writer must not produce pending + capacity marker + node-started).
_PENDING_WRITERS: Final[frozenset[str]] = frozenset(
    {
        "core/dispatch.py",
        "core/pipeline_engine/executor_parts/admission.py",
        "core/pipeline_engine/executor_parts/run_execute.py",
        "core/pipeline_engine/recovery.py",
        "core/run_admission.py",
        "core/worker_handoff.py",
    }
)
_MARKER_WRITERS: Final[frozenset[str]] = frozenset({"core/cron_helpers.py", "core/dispatch.py", "core/pipeline_engine/executor_parts/admission.py"})
_CLAIM_TOKEN_WRITERS: Final[frozenset[str]] = frozenset({"core/dispatch.py", "core/pipeline_execution.py", "db/models/run.py"})
_DISPATCHED_AT_WRITERS: Final[frozenset[str]] = frozenset({"core/dispatch.py", "core/run_admission.py", "core/worker_handoff.py"})
#: The ``sandbox_dispatch_state`` writer moved from ``node_runner.py`` to
#: ``node_inflight.py`` in the FAR-3163 concurrency/in-flight seam extraction
#: (PR #4292); ``node_runner`` now only delegates to it and keeps no SQL write.
_SANDBOX_STATE_WRITERS: Final[frozenset[str]] = frozenset({"core/cron_helpers.py", "core/pipeline_engine/node_inflight.py", "core/runner_capacity.py"})


def test_writer_census_pending() -> None:
    """Every writer of ``runs.status = 'pending'`` is enumerated and pinned."""
    patterns = (
        r"set\s+status\s*=\s*'pending'",
        r"then\s+'pending'",
        r"update_run_status\s*\([^;]*['\"]pending['\"]",
        r"_ref\(\s*['\"]update_run_status['\"]\s*\)\s*\([^;]*['\"]pending['\"]",
        r"return\s+['\"]pending['\"]\s*,",
    )
    discovered = _field_write_files(patterns)
    assert discovered == _PENDING_WRITERS, f"pending writers drifted: pinned={sorted(_PENDING_WRITERS)} discovered={sorted(discovered)}"


def test_writer_census_capacity_markers() -> None:
    """Every writer of a capacity marker ``error_code`` is enumerated and pinned."""
    patterns = (
        r"error_code\s*=\s*decline_code",
        r"error_code\s*=\s*ERROR_CODE_(ORG_CAPACITY_LIMITED|PIPELINE_CAPACITY)",
        r"bindparams\(\s*code\s*=\s*ERROR_CODE_PIPELINE_CAPACITY",
        r"set\s+error_code\s*=\s*:code",
        r"set\s+error_code\s*=\s*case\s+when\s+error_code",
    )
    discovered = _field_write_files(patterns)
    assert discovered == _MARKER_WRITERS, f"marker writers drifted: pinned={sorted(_MARKER_WRITERS)} discovered={sorted(discovered)}"


def test_writer_census_claim_token() -> None:
    """Every writer of ``runs.claim_token`` (a fresh per-claim token) is enumerated."""
    patterns = (
        r"claim_token\s*=\s*case\s+when\s+claim_token\s+is\s+null",
        r"set\b(?:(?!\bwhere\b)[\s\S]){0,600}?claim_token\s*=\s*:tok",  # a SET clause, never a WHERE fence
        r"claim_token\s*=\s*:tok,",  # a SET clause (trailing comma)
    )
    discovered = _field_write_files(patterns, text_extra=(r"server_default\s*=\s*_GenRandomUuid",))
    assert discovered == _CLAIM_TOKEN_WRITERS, f"claim_token writers drifted: pinned={sorted(_CLAIM_TOKEN_WRITERS)} discovered={sorted(discovered)}"


def test_writer_census_dispatched_at() -> None:
    """Every writer of ``runs.dispatched_at`` is enumerated and pinned."""
    patterns = (r"set\s+dispatched_at\s*=\s*now\(\)", r"dispatched_at\s*=\s*null")
    discovered = _field_write_files(patterns)
    assert discovered == _DISPATCHED_AT_WRITERS, f"dispatched_at writers drifted: pinned={sorted(_DISPATCHED_AT_WRITERS)} discovered={sorted(discovered)}"


def test_writer_census_sandbox_dispatch_state() -> None:
    """Every writer of ``runs.sandbox_dispatch_state`` is enumerated and pinned."""
    patterns = (r"set\s+sandbox_dispatch_state", r"sandbox_dispatch_state\s*=\s*null")
    discovered = _field_write_files(patterns)
    assert discovered == _SANDBOX_STATE_WRITERS, f"sandbox_dispatch_state writers drifted: pinned={sorted(_SANDBOX_STATE_WRITERS)} discovered={sorted(discovered)}"


def test_no_writer_produces_pending_marker_and_node_started() -> None:
    """P3 structural guard: the pending+marker producers are PRE-node, and the node
    reset clears the marker.

    The census above shows which files write each field. This test pins the three
    structural facts that keep the forbidden triple (pending + capacity marker +
    node-started) unreachable as the code grows:

    * a capacity demote to pending writes a marker only from the executor's
      pre-execution admission (``_demote_for_capacity`` names no node-start phase);
    * the reconcile retry reset that CAN see a running row EXCLUDES the node-started
      phase from its reset arm (so a node-started run is never reset to pending);
    * the fenced pending reset clears ``error_code`` (so a node-started run reset to
      pending never keeps a capacity marker).

    Removing any one of these turns a reachable state into pending + marker +
    node-started — the P3 violation the model proves unreachable.
    """
    from farna.core.pipeline_engine.executor import PipelineExecutor

    admission = inspect.getsource(PipelineExecutor._demote_for_capacity)
    assert '"pending"' in admission, "the demote must move the run back to pending"
    assert "first_node_dispatched" not in admission, "the demote that writes a capacity marker must be pre-node"
    assert PHASE_FIRST_NODE_DISPATCHED not in admission, "the demote that writes a capacity marker must be pre-node"

    reconcile = ra.__dict__["_RECONCILE_RUNS_SQL"].text
    assert "THEN 'pending'" in reconcile, "the reconcile reset is the retry reset"
    assert "dispatch_phase <> :first_node_phase" in reconcile, "the retry reset must exclude the node-started phase"

    run_execute = (_SRC / "core" / "pipeline_engine" / "executor_parts" / "run_execute.py").read_text(encoding="utf-8")
    assert "status='pending', error_code=NULL" in run_execute, "the fenced pending reset must clear the capacity marker"

    from farna.core.pipeline_engine import recovery

    override_source = inspect.getsource(recovery._override_flip_values)
    assert 'return "pending", {"status": "pending"}, None' in override_source, "the zero-node override flips pre-node only"
    assert "_RECOVERY_LOCK_STATUS" in override_source, "the node-started override flips to the resume-lock status, never pending"


# ---------------------------------------------------------------------------
# 4. The bidirectional doc map.
# ---------------------------------------------------------------------------
#: Every property id -> the test that proves it. The doc must name each pair, and
#: each test must name the doc. Adding or renaming a property test means updating
#: this map, the doc, and nothing silently drifts.
_PROPERTY_TESTS: Final[dict[str, str]] = {
    "P1": "test_p1_a_duplicate_claim_of_a_live_run_loses",
    "P2": "test_p2_liveness_forward_progress",
    "P2a": "test_p2_totality_covers_every_pending_shape",
    "P2-safety": "test_p2_supersession_never_terminalises_a_live_run",
    "P3": "test_p3_no_pending_marker_is_node_started",
    "P4": "test_p4_a_live_claim_is_never_redispatched",
    "P5": "test_p5_the_script_lease_has_a_single_holder",
    "D1": "test_differential_expiry_without_pending_guard_fails",
    "D2": "test_differential_redispatch_ignoring_a_live_reservation_fails",
    "D3": "test_differential_admission_without_self_credit_fails",
    "V": "test_vacuous_liveness_cannot_distinguish",
}


def test_doc_maps_every_property_to_its_test() -> None:
    """Bidirectional: the doc names every property + its test, and the tests name it."""
    doc = _DOC.read_text(encoding="utf-8")
    for property_id, test_name in _PROPERTY_TESTS.items():
        assert property_id in doc, f"the doc does not name property {property_id}"
        assert test_name in doc, f"the doc does not name test {test_name} for {property_id}"
    # The test side names the doc, and every named test really exists in the module.
    import tests.architecture.test_run_admission_fleet_model as model_tests

    model_source = Path(model_tests.__file__).read_text(encoding="utf-8")
    assert "run-admission-fleet-model.md" in model_source, "the model test must name the design record"
    assert "run-admission-fleet-model.md" in Path(__file__).read_text(encoding="utf-8"), "the wiring test must name the design record"
    for test_name in _PROPERTY_TESTS.values():
        assert hasattr(model_tests, test_name), f"the doc names {test_name}, which does not exist"
