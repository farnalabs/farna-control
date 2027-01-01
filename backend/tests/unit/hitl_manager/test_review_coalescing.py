"""Unit tests for farna.core.hitl_manager.gate_coalescing (FAR-604 D4).

Mock/fake based — no Postgres. Covers the gate-raise coalescing decision:

* runs without a coalesce key (non-webhook triggers) always raise;
* no open gate for the same (pipeline, gate id, entity key) → raise;
* unchanged governance revision (input hash + frozen snapshot governance
  fingerprint) → reuse: the duplicate run is skipped (no supersede UPDATE);
* changed governance revision → supersede: the old gate is system-closed
  ``rejected``, the parked old run un-parks, and the new run raises fresh;
* a claimer winning the race before the close-out skips the supersede;
* qa F2: Postgres takes a transaction-scoped advisory lock (per work item)
  before the scan; non-Postgres backends skip it;
* qa F3: the candidate scan only considers gates of LIVE runs
  (awaiting_human/hitl_parked) — a terminal run's orphaned gate is never a
  reuse candidate;
* qa F12(a): the candidate scan binds the org + pipeline explicitly (two-org
  isolation: an org-A open gate is invisible to an org-B scan).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from farna.core.hitl_manager.gate_coalescing import (
    _coalesce_lock_key,
    evaluate_gate_coalescing,
)
from farna.core.hitl_manager.revision import revision_for_snapshot
from farna.db.models.hitl_claim import HitlClaim
from farna.db.models.pipeline_snapshot import PipelineSnapshot

ORG_ID = uuid.UUID("18348064-eca3-4aa7-be96-8f6c9123efd0")
OTHER_ORG_ID = uuid.UUID("2b6d9f0a-1c3e-4d5b-8a7f-9e0d1c2b3a4c")
PIPELINE_ID = uuid.UUID("00000000-0000-0000-0000-000000006666")
RUN_ID = uuid.UUID("fb4b1368-68ca-4125-8091-ca8d7c25839e")
OLD_RUN_ID = uuid.UUID("0b0e2f60-1f47-4bda-9aeb-6f6fdd807d3c")
CLAIMANT_ID = uuid.UUID("3c1d2e3f-4a5b-6c7d-8e9f-0a1b2c3d4e5f")
GATE = "hitl_review_review_publish"
KEY = "github:farnalabs/modulo:pr:42"
HASH_A = "a" * 64
HASH_B = "b" * 64
_SUPERSEDE_REASON_MARKER = "superseded_by_newer_payload"


def _snapshot_row(*, version: int = 1, **overrides: Any) -> PipelineSnapshot:
    values: dict[str, Any] = {
        "id": uuid.uuid4(),
        "organisation_id": ORG_ID,
        "pipeline_id": PIPELINE_ID,
        "snapshot_version": version,
        "graph_json": {"nodes": [{"id": "n1", "agent_prompt": "base"}], "edges": []},
        "connector_bindings_json": [],
        "schema_pins_json": [],
        "prompt_pins_json": [],
        "model_backend_pins_json": [],
        "config_json": {},
        "run_context_defaults": {},
        "default_autonomy_level": "manual_approval",
        "max_autonomy_level": "manual_approval",
    }
    values.update(overrides)
    return PipelineSnapshot(**values)


_GOVERNANCE_SNAPSHOT_A = _snapshot_row(version=1)
_GOVERNANCE_SNAPSHOT_B = _snapshot_row(version=2)
_CHANGED_GOVERNANCE_SNAPSHOT = _snapshot_row(
    version=3,
    graph_json={"nodes": [{"id": "n1", "agent_prompt": "changed"}], "edges": []},
)


def _payload(*, key: str | None = KEY) -> dict[str, Any]:
    payload: dict[str, Any] = {"input": "value"}
    if key is not None:
        payload["_coalesce_key"] = key
    return payload


def _open_claim() -> MagicMock:
    claim = MagicMock(spec=HitlClaim)
    claim.id = uuid.uuid4()
    claim.run_id = OLD_RUN_ID
    claim.review_id = GATE
    claim.pipeline_id = PIPELINE_ID
    claim.organisation_id = ORG_ID
    claim.decision = None
    claim.account_id = None
    claim.created_at = datetime.now(UTC)
    claim.revision = revision_for_snapshot(HASH_A, _GOVERNANCE_SNAPSHOT_A)
    return claim


def _claimed_claim() -> MagicMock:
    """An UNDECIDED gate held by a human (account_id set) — FAR-2837."""
    claim = _open_claim()
    claim.account_id = CLAIMANT_ID
    claim.claim_token = "tok-held"
    claim.claimed_at = datetime.now(UTC)
    return claim


def _update_values(stmt: Any) -> dict[str, Any]:
    """Extract an UPDATE's ``.values()`` mapping (column name -> value)."""
    return {col.name: expr.value for col, expr in stmt._values.items()}


class _CoalesceSession:
    """Session double dispatching on the evaluate_gate_coalescing call order.

    1. run payload SELECT        → .first() → (payload,) or None
    2. snapshot/hash SELECT      → .first() → (input_hash, snapshot) or None
    3. advisory lock (pg ONLY)   → dummy result
    4. candidate gates SELECT    → .all()   → candidates
    5. supersede UPDATE (opt.)   → .rowcount
    6. un-park UPDATE (opt.)     → .rowcount

    ``dialect`` selects the advisory-lock branch (Postgres only, qa F2).
    A key-less run stops after statement 1 and never issues statement 2.
    """

    def __init__(
        self,
        *,
        run_row: tuple[Any, ...] | None,
        candidates: list[tuple[Any, ...]],
        supersede_rowcount: int = 1,
        dialect: str = "sqlite",
        snapshot_row_missing: bool = False,
    ) -> None:
        self._run_row = run_row
        self._candidates = candidates
        self._supersede_rowcount = supersede_rowcount
        self._dialect = dialect
        self._snapshot_row_missing = snapshot_row_missing
        self.statements: list[Any] = []
        self.params_seen: list[dict[str, Any]] = []
        # FAR-1610: the caller-side transaction-scoped lock bound
        # (``set_mutation_row_lock_timeout``) is issued BEFORE the first lock.
        # It is not one of the coalescing DECISION statements this double
        # models, so it is recorded separately and kept out of the index-based
        # dispatch (which would otherwise shift by one on Postgres).
        self.bound_statements: list[Any] = []
        self.bound_params: list[dict[str, Any] | None] = []
        self.issue_order: list[str] = []

    def get_bind(self) -> Any:
        return SimpleNamespace(dialect=SimpleNamespace(name=self._dialect))

    async def execute(self, stmt: Any, params: dict[str, Any] | None = None) -> Any:
        if "set_config('lock_timeout'" in str(stmt):
            self.bound_statements.append(stmt)
            self.bound_params.append(params)
            self.issue_order.append("bound")
            return MagicMock()
        self.issue_order.append("stmt")
        self.statements.append(stmt)
        self.params_seen.append(dict(params or {}))
        index = len(self.statements)
        result = MagicMock()
        if index == 1:
            result.first.return_value = None if self._run_row is None else (self._run_row[0],)
            return result
        if index == 2:
            result.first.return_value = None if (self._run_row is None or self._snapshot_row_missing) else (self._run_row[1], self._run_row[2])
            return result
        candidates_index = 3
        if self._dialect == "postgresql":
            if index == 3:
                return result  # the advisory lock
            candidates_index = 4
        if index == candidates_index:
            result.all.return_value = list(self._candidates)
            return result
        result.rowcount = self._supersede_rowcount
        return result


def _run_row(payload: dict[str, Any] | None, input_hash: str, snapshot: PipelineSnapshot | None = _GOVERNANCE_SNAPSHOT_B) -> tuple[dict[str, Any] | None, str, PipelineSnapshot | None]:
    return (payload, input_hash, snapshot)


def _bound_values(stmt: Any) -> set[str]:
    return {str(v) for v in stmt.compile().params.values()}


class TestEvaluateGateCoalescing:
    async def test_missing_run_row_raises(self) -> None:
        session = _CoalesceSession(run_row=None, candidates=[])
        outcome = await evaluate_gate_coalescing(session, run_id=RUN_ID, review_id=GATE, pipeline_id=PIPELINE_ID, org_id=ORG_ID)
        assert outcome == "raise"
        assert len(session.statements) == 1

    async def test_no_coalesce_key_always_raises(self) -> None:
        session = _CoalesceSession(run_row=_run_row(_payload(key=None), HASH_A), candidates=[])
        outcome = await evaluate_gate_coalescing(session, run_id=RUN_ID, review_id=GATE, pipeline_id=PIPELINE_ID, org_id=ORG_ID)
        assert outcome == "raise"
        # No candidate scan at all — non-webhook runs are never coalesced.
        assert len(session.statements) == 1

    async def test_no_coalesce_key_skips_snapshot_and_revision_resolution(self) -> None:
        """FAR-3754: a key-less run returns ``raise`` after reading only
        ``Run.input_payload`` — it must not join the frozen snapshot or
        fingerprint the governance revision (pointless work on the hot path)."""
        session = _CoalesceSession(run_row=_run_row(_payload(key=None), HASH_A), candidates=[])
        with patch(
            "farna.core.hitl_manager.gate_coalescing.revision_for_snapshot",
            side_effect=AssertionError("revision_for_snapshot must not run without a coalesce key"),
        ):
            outcome = await evaluate_gate_coalescing(session, run_id=RUN_ID, review_id=GATE, pipeline_id=PIPELINE_ID, org_id=ORG_ID)
        assert outcome == "raise"
        assert len(session.statements) == 1
        assert "pipeline_snapshots" not in str(session.statements[0])

    async def test_missing_snapshot_row_raises(self) -> None:
        """A key-bearing run whose frozen snapshot row is missing still raises
        fresh (the snapshot join returns nothing)."""
        session = _CoalesceSession(
            run_row=_run_row(_payload(), HASH_A),
            candidates=[(_open_claim(), _payload())],
            snapshot_row_missing=True,
        )
        outcome = await evaluate_gate_coalescing(session, run_id=RUN_ID, review_id=GATE, pipeline_id=PIPELINE_ID, org_id=ORG_ID)
        assert outcome == "raise"
        assert len(session.statements) == 2

    async def test_no_open_gate_raises(self) -> None:
        session = _CoalesceSession(run_row=_run_row(_payload(), HASH_A), candidates=[])
        outcome = await evaluate_gate_coalescing(session, run_id=RUN_ID, review_id=GATE, pipeline_id=PIPELINE_ID, org_id=ORG_ID)
        assert outcome == "raise"
        assert len(session.statements) == 3

    async def test_same_entity_key_required(self) -> None:
        other_key = "github:farnalabs/modulo:pr:43"
        session = _CoalesceSession(
            run_row=_run_row(_payload(), HASH_A),
            candidates=[(_open_claim(), _payload(key=other_key))],
        )
        outcome = await evaluate_gate_coalescing(session, run_id=RUN_ID, review_id=GATE, pipeline_id=PIPELINE_ID, org_id=ORG_ID)
        assert outcome == "raise"
        assert len(session.statements) == 3

    @patch("farna.core.hitl_manager.gate_coalescing.append_audit_event", new_callable=AsyncMock)
    async def test_same_sha_reuses_open_gate_no_second_gate(self, audit: AsyncMock) -> None:
        """Same-key same-revision re-dispatch (distinct snapshot rows with
        identical governance content) → no second gate: the existing gate
        decides, the duplicate run is skipped (executor terminalises it)."""
        session = _CoalesceSession(
            run_row=_run_row(_payload(), HASH_A),
            candidates=[(_open_claim(), _payload())],
        )
        outcome = await evaluate_gate_coalescing(session, run_id=RUN_ID, review_id=GATE, pipeline_id=PIPELINE_ID, org_id=ORG_ID)
        assert outcome == "reuse"
        # Pure decision + audit — no gate-closing / un-park writes issued.
        assert len(session.statements) == 3
        audit.assert_awaited_once()

    @patch("farna.core.hitl_manager.gate_coalescing.append_audit_event", new_callable=AsyncMock)
    async def test_condition_result_member_never_affects_the_decision(self, audit: AsyncMock) -> None:
        """FAR-688: the interrupt payload now carries a ``condition_result``
        member. The coalescing decision keys on the governance revision
        (``runs.input_hash`` + frozen snapshot governance fingerprint) and the
        ``_coalesce_key`` extract — a payload carrying ``condition_result``
        coalesces exactly as it would without it (unchanged governance reuses,
        changed governance supersedes)."""
        stamped: dict[str, Any] = {
            "input": "value",
            "_coalesce_key": KEY,
            "condition_result": {"expression": "output.review", "value": "true"},
        }
        session_reuse = _CoalesceSession(
            run_row=_run_row(stamped, HASH_A),
            candidates=[(_open_claim(), _payload())],
        )
        outcome_reuse = await evaluate_gate_coalescing(session_reuse, run_id=RUN_ID, review_id=GATE, pipeline_id=PIPELINE_ID, org_id=ORG_ID)
        assert outcome_reuse == "reuse"
        # Pure decision — no supersede writes issued either way.
        assert len(session_reuse.statements) == 3

        session_supersede = _CoalesceSession(
            run_row=_run_row(stamped, HASH_B),
            candidates=[(_open_claim(), _payload())],
        )
        outcome_supersede = await evaluate_gate_coalescing(session_supersede, run_id=RUN_ID, review_id=GATE, pipeline_id=PIPELINE_ID, org_id=ORG_ID)
        assert outcome_supersede == "raise"
        # The old gate was superseded (close-out + un-park) exactly as with a
        # condition_result-free payload.
        assert len(session_supersede.statements) == 5
        # One gate-coalesced audit on the reuse, then (on the supersede) the
        # run-scoped evidence PLUS the gate-level superseded audit.
        assert audit.await_count == 3
        event_types = [c.kwargs["event_type"] for c in audit.await_args_list]
        assert event_types.count("hitl.gate_coalesced") == 1
        assert event_types.count("hitl.gate_decided") == 1
        assert event_types.count("hitl.gate_superseded") == 1

    @patch("farna.core.hitl_manager.gate_coalescing.append_audit_event", new_callable=AsyncMock)
    async def test_changed_sha_supersedes_old_gate_and_raises_fresh(self, audit: AsyncMock) -> None:
        """Changed input hash → old gate auto-rejected + parked old run
        un-parked, new run raises fresh."""
        session = _CoalesceSession(
            run_row=_run_row(_payload(), HASH_B),
            candidates=[(_open_claim(), _payload())],
        )
        outcome = await evaluate_gate_coalescing(session, run_id=RUN_ID, review_id=GATE, pipeline_id=PIPELINE_ID, org_id=ORG_ID)
        assert outcome == "raise"
        assert len(session.statements) == 5
        # Statement 4 = the old gate's system-committed rejection (stamped
        # with the gate id + supersede reason, per the FAR-541 shape).
        close_values = _bound_values(session.statements[3])
        assert "rejected" in close_values
        assert any(GATE in v for v in close_values)
        assert any(_SUPERSEDE_REASON_MARKER in v for v in close_values)
        # Statement 5 = the parked old run un-parks (hitl_parked → awaiting_human).
        unpark_values = _bound_values(session.statements[4])
        assert "hitl_parked" in unpark_values
        assert "awaiting_human" in unpark_values
        assert str(OLD_RUN_ID) in unpark_values
        # Two appends: the run-scoped supersede evidence, then the fail-open
        # gate-level audit.
        assert audit.await_count == 2
        assert audit.await_args_list[0].kwargs["event_type"] == "hitl.gate_decided"
        assert audit.await_args_list[1].kwargs["event_type"] == "hitl.gate_superseded"

    @patch("farna.core.hitl_manager.gate_coalescing.append_audit_event", new_callable=AsyncMock)
    async def test_supersede_emits_run_scoped_supersede_evidence(self, audit: AsyncMock) -> None:
        """FIX 1: the supersede decision lands in the OLD run's signed pack.

        The close-out writes the decision directly on the claim row, bypassing
        the decision path's evidence emitter, so this event is what makes the
        supersede visible to the run's evidence pack.
        """
        old_claim = _open_claim()
        old_claim.context_json = {"source_node_id": "review-node"}
        old_claim.gate_config_json = {"label": "Publish approval"}
        old_claim.revision = "sha-abc"
        session = _CoalesceSession(
            run_row=_run_row(_payload(), HASH_B),
            candidates=[(old_claim, _payload())],
        )
        outcome = await evaluate_gate_coalescing(session, run_id=RUN_ID, review_id=GATE, pipeline_id=PIPELINE_ID, org_id=ORG_ID)
        assert outcome == "raise"

        evidence_call = next(c for c in audit.await_args_list if c.kwargs["event_type"] == "hitl.gate_decided")
        assert evidence_call.kwargs["resource_type"] == "run"
        assert evidence_call.kwargs["resource_id"] == OLD_RUN_ID
        payload = evidence_call.kwargs["payload_json"]
        assert payload["pipeline_run_id"] == str(OLD_RUN_ID)
        assert payload["review_id"] == GATE
        assert payload["node_id"] == "review-node"
        assert payload["gate_label"] == "Publish approval"
        assert payload["decision"] == "rejected"
        assert payload["outcome"] == "superseded"
        assert payload["reason"] == "gate_superseded"
        assert payload["output_modified"] is False
        assert payload["revision"] == "sha-abc"
        assert payload["actor_account_id"] is None
        assert payload["actor_display_name"] is None
        assert payload["decided_at"] is not None
        assert payload["credential_class"] is None
        assert payload["required_approvals"] == 1

    @patch("farna.core.hitl_manager.gate_coalescing.append_audit_event", new_callable=AsyncMock)
    async def test_supersede_evidence_failure_rolls_back_the_decision(self, audit: AsyncMock) -> None:
        """FIX 1: the supersede evidence append fails CLOSED (raises)."""
        audit.side_effect = RuntimeError("evidence append down")
        session = _CoalesceSession(
            run_row=_run_row(_payload(), HASH_B),
            candidates=[(_open_claim(), _payload())],
        )
        with pytest.raises(RuntimeError, match="evidence append down"):
            await evaluate_gate_coalescing(session, run_id=RUN_ID, review_id=GATE, pipeline_id=PIPELINE_ID, org_id=ORG_ID)
        # The run-scoped evidence is the FIRST append; the decision rides the
        # same transaction, so the failure prevents the gate close-out standing.
        assert audit.await_count == 1

    @patch("farna.core.hitl_manager.gate_coalescing.append_audit_event", new_callable=AsyncMock)
    async def test_supersede_race_with_claimer_skips(self, audit: AsyncMock) -> None:
        """A claimer taking the old gate between scan and close-out skips the
        supersede (no decide, no un-park) and the new run still raises."""
        session = _CoalesceSession(
            run_row=_run_row(_payload(), HASH_B),
            candidates=[(_open_claim(), _payload())],
            supersede_rowcount=0,
        )
        outcome = await evaluate_gate_coalescing(session, run_id=RUN_ID, review_id=GATE, pipeline_id=PIPELINE_ID, org_id=ORG_ID)
        assert outcome == "raise"
        # Only the guarded close-out attempt ran; the un-park never fired.
        assert len(session.statements) == 4
        audit.assert_not_awaited()

    @patch("farna.core.hitl_manager.gate_coalescing.append_audit_event", new_callable=AsyncMock)
    async def test_candidate_scan_is_open_gate_scoped(self, audit: AsyncMock) -> None:
        """The candidate query filters on pipeline + gate id + undecided state.

        FAR-2837: the scan includes undecided CLAIMED gates too (not only
        unclaimed ones) so a held gate whose revision changed can be
        superseded — the ``account_id IS NULL`` restriction is gone.
        """
        session = _CoalesceSession(run_row=_run_row(_payload(), HASH_A), candidates=[])
        await evaluate_gate_coalescing(session, run_id=RUN_ID, review_id=GATE, pipeline_id=PIPELINE_ID, org_id=ORG_ID)
        sql = str(session.statements[2])
        assert "hitl_claims" in sql
        assert "runs" in sql
        assert "decision IS NULL" in sql
        # FAR-2837: claimed-but-undecided gates are candidates now.
        assert "account_id IS NULL" not in sql


class TestCandidateScanIsolation:
    """qa F3 + F12(a): the candidate scan only considers LIVE runs' open
    gates and binds the org + pipeline explicitly (two-org isolation)."""

    async def test_candidates_are_live_run_gates_only(self) -> None:
        """qa F3: the scan's WHERE carries the live-status filter — a
        terminal run's orphaned open gate is never a reuse candidate."""
        session = _CoalesceSession(run_row=_run_row(_payload(), HASH_A), candidates=[])
        await evaluate_gate_coalescing(session, run_id=RUN_ID, review_id=GATE, pipeline_id=PIPELINE_ID, org_id=ORG_ID)
        sql = str(session.statements[2])
        assert "status IN" in sql
        # The status literals ride as a bound (POSTCOMPILE) list — assert on
        # the compiled params, not the rendered SQL text.
        compiled_params: set[str] = set()
        for value in session.statements[2].compile().params.values():
            if isinstance(value, (list, tuple, set, frozenset)):
                compiled_params.update(str(item) for item in value)
            else:
                compiled_params.add(str(value))
        assert "awaiting_human" in compiled_params
        assert "hitl_parked" in compiled_params
        assert "failed" not in compiled_params

    async def test_candidate_scan_binds_org_and_pipeline(self) -> None:
        """qa F12(a): the compiled candidate statement binds the caller's
        org + pipeline — the scan can never widen past them (RLS is defence
        in depth, not the only guard)."""
        session = _CoalesceSession(run_row=_run_row(_payload(), HASH_A), candidates=[])
        await evaluate_gate_coalescing(session, run_id=RUN_ID, review_id=GATE, pipeline_id=PIPELINE_ID, org_id=ORG_ID)
        params = session.statements[2].compile().params
        param_values = {str(v) for v in params.values()}
        assert str(ORG_ID) in param_values
        assert str(PIPELINE_ID) in param_values
        assert str(RUN_ID) in param_values  # the != run_id exclusion

    @patch("farna.core.hitl_manager.gate_coalescing.append_audit_event", new_callable=AsyncMock)
    async def test_two_org_scans_never_cross(self, audit: AsyncMock) -> None:
        """qa F12(a): org A's open gate is INVISIBLE to an org-B scan — the
        org-B call binds org-B's id, finds no candidates, and the outcome is
        ``raise`` (the new run raises its own gate)."""
        session_a = _CoalesceSession(
            run_row=_run_row(_payload(), HASH_A),
            candidates=[(_open_claim(), _payload())],
        )
        outcome_a = await evaluate_gate_coalescing(session_a, run_id=RUN_ID, review_id=GATE, pipeline_id=PIPELINE_ID, org_id=ORG_ID)
        assert outcome_a == "reuse"

        session_b = _CoalesceSession(run_row=_run_row(_payload(), HASH_B), candidates=[])
        outcome_b = await evaluate_gate_coalescing(session_b, run_id=RUN_ID, review_id=GATE, pipeline_id=PIPELINE_ID, org_id=OTHER_ORG_ID)
        assert outcome_b == "raise"
        params_b = session_b.statements[2].compile().params
        param_values_b = {str(v) for v in params_b.values()}
        assert str(OTHER_ORG_ID) in param_values_b
        assert str(ORG_ID) not in param_values_b


class TestAdvisoryLockSerialisation:
    """qa F2: concurrent duplicate deliveries serialise on a transaction-
    scoped advisory lock BEFORE any of them scans."""

    async def test_postgres_takes_lock_before_scan(self) -> None:
        session = _CoalesceSession(
            run_row=_run_row(_payload(), HASH_A),
            candidates=[],
            dialect="postgresql",
        )
        await evaluate_gate_coalescing(session, run_id=RUN_ID, review_id=GATE, pipeline_id=PIPELINE_ID, org_id=ORG_ID)
        lock_stmt = str(session.statements[2])
        assert "pg_advisory_xact_lock" in lock_stmt
        assert "hashtext" in lock_stmt
        # The lock key names the work item (org:pipeline:gate:entity key).
        assert session.params_seen[2] == {"key": _coalesce_lock_key(ORG_ID, PIPELINE_ID, GATE, KEY)}
        # The lock is issued BEFORE the candidate scan.
        assert "hitl_claims" not in lock_stmt

    async def test_non_postgres_skips_the_lock(self) -> None:
        """Advisory locks are a Postgres feature — other backends skip the
        lock statement entirely (SQLite is single-writer anyway)."""
        session = _CoalesceSession(run_row=_run_row(_payload(), HASH_A), candidates=[])
        await evaluate_gate_coalescing(session, run_id=RUN_ID, review_id=GATE, pipeline_id=PIPELINE_ID, org_id=ORG_ID)
        assert all("pg_advisory_xact_lock" not in str(s) for s in session.statements)

    async def test_no_coalesce_key_never_takes_the_lock(self) -> None:
        """The lock is keyed on the entity key — a key-less run returns
        before any locking statement is issued."""
        session = _CoalesceSession(run_row=_run_row(_payload(key=None), HASH_A), candidates=[], dialect="postgresql")
        outcome = await evaluate_gate_coalescing(session, run_id=RUN_ID, review_id=GATE, pipeline_id=PIPELINE_ID, org_id=ORG_ID)
        assert outcome == "raise"
        assert all("pg_advisory_xact_lock" not in str(s) for s in session.statements)


class TestServerSideKeyFilter:
    """qa F9: the work-item key match is pushed server-side on Postgres —
    the bounded candidate scan stops hauling candidates' full input_payload
    JSONB just to compare one field."""

    async def test_postgres_filters_key_server_side_and_skips_payload_haul(self) -> None:
        session = _CoalesceSession(run_row=_run_row(_payload(), HASH_A), candidates=[], dialect="postgresql")
        await evaluate_gate_coalescing(session, run_id=RUN_ID, review_id=GATE, pipeline_id=PIPELINE_ID, org_id=ORG_ID)
        sql = str(session.statements[3])
        assert "jsonb_extract_path_text" in sql
        # input_payload appears ONLY in the server-side filter — the SELECT
        # hauls claims, never payloads.
        assert sql.count("input_payload") == 1

    async def test_non_postgres_hauls_payloads_for_client_side_match(self) -> None:
        """Non-Postgres backends have no JSON path filter: payloads stay in
        the SELECT and the key match happens client-side."""
        session = _CoalesceSession(run_row=_run_row(_payload(), HASH_A), candidates=[])
        await evaluate_gate_coalescing(session, run_id=RUN_ID, review_id=GATE, pipeline_id=PIPELINE_ID, org_id=ORG_ID)
        sql = str(session.statements[2])
        assert "jsonb_extract_path_text" not in sql
        assert "input_payload" in sql


class TestCallerLockBound:
    """FAR-1610: the supersede path locks the hot ``runs`` row (via the shared
    ``unpark_parked_run``), and the per-work-item advisory lock is taken in the
    caller's transaction. The caller-side transaction-scoped bound must be
    issued BEFORE the first lock — the shared CRUD function stays unbounded
    (FAR-1601)."""

    async def test_postgres_issues_the_bound_before_any_lock(self) -> None:
        session = _CoalesceSession(
            run_row=_run_row(_payload(), HASH_A),
            candidates=[],
            dialect="postgresql",
        )
        await evaluate_gate_coalescing(session, run_id=RUN_ID, review_id=GATE, pipeline_id=PIPELINE_ID, org_id=ORG_ID)
        assert session.bound_statements, "the caller-side lock bound must be issued"
        bound_sql = str(session.bound_statements[0])
        assert "set_config('lock_timeout'" in bound_sql
        # Transaction-scoped: set_config(..., is_local => true) — reverts at
        # COMMIT/ROLLBACK, never leaks onto a pooled connection.
        assert ", true)" in bound_sql
        assert session.bound_params[0] == {"val": "5000ms"}
        # FIRST statement of the call — before the run read and the advisory lock.
        assert session.issue_order[0] == "bound"

    async def test_non_postgres_takes_the_no_op_gate(self) -> None:
        """SQLite/MariaDB have no ``lock_timeout`` — the bound no-ops (the
        dialect gate), so no bound statement is issued."""
        session = _CoalesceSession(run_row=_run_row(_payload(), HASH_A), candidates=[])
        await evaluate_gate_coalescing(session, run_id=RUN_ID, review_id=GATE, pipeline_id=PIPELINE_ID, org_id=ORG_ID)
        assert not session.bound_statements


class TestClaimedGateCoalescing:
    """FAR-2837: an undecided gate HELD by a human (account_id set) is a
    candidate too.

    * same revision -> reuse (one gate per work item; no duplicate gate for the
      revision the reviewer already holds);
    * changed revision -> supersede deliberately, RELEASING the claim, so a
      human is never left reviewing a revision the work item has moved past.
    """

    @patch("farna.core.hitl_manager.gate_coalescing.append_audit_event", new_callable=AsyncMock)
    async def test_claimed_same_sha_reuses_the_held_gate(self, audit: AsyncMock) -> None:
        """A duplicate delivery of the revision the reviewer already holds does
        NOT raise a second gate — the held gate decides (reuse)."""
        session = _CoalesceSession(
            run_row=_run_row(_payload(), HASH_A),
            candidates=[(_claimed_claim(), _payload())],
        )
        outcome = await evaluate_gate_coalescing(session, run_id=RUN_ID, review_id=GATE, pipeline_id=PIPELINE_ID, org_id=ORG_ID)
        assert outcome == "reuse"
        # Pure decision + audit — no supersede write.
        assert len(session.statements) == 3
        audit.assert_awaited_once()
        assert audit.await_args.kwargs["event_type"] == "hitl.gate_coalesced"

    @patch("farna.core.hitl_manager.gate_coalescing.append_audit_event", new_callable=AsyncMock)
    async def test_claimed_changed_sha_supersedes_and_releases_the_claim(self, audit: AsyncMock) -> None:
        """A held gate whose revision changed is superseded: closed rejected AND
        its claim RELEASED (account_id / claim_token / claimed_at cleared), the
        parked run un-parked, and the new run raises fresh."""
        session = _CoalesceSession(
            run_row=_run_row(_payload(), HASH_B),
            candidates=[(_claimed_claim(), _payload())],
        )
        outcome = await evaluate_gate_coalescing(session, run_id=RUN_ID, review_id=GATE, pipeline_id=PIPELINE_ID, org_id=ORG_ID)
        assert outcome == "raise"
        # payload read, snapshot/hash read, scan, supersede UPDATE, un-park.
        assert len(session.statements) == 5
        close_values = _update_values(session.statements[3])
        assert close_values["decision"] == "rejected"
        # The claim is released: claimant + token cleared, claimed_at reset.
        assert close_values["account_id"] is None
        assert close_values["claim_token"] is None
        assert close_values["claimed_at"] is None
        assert _SUPERSEDE_REASON_MARKER in str(close_values["decision_payload"])
        # The guarded close-out pins the claimant we are releasing.
        assert "account_id = " in str(session.statements[3])
        # Statement 5 = the parked old run un-parks.
        unpark_values = _bound_values(session.statements[4])
        assert "hitl_parked" in unpark_values
        assert "awaiting_human" in unpark_values
        assert str(OLD_RUN_ID) in unpark_values
        assert audit.await_count == 2
        assert audit.await_args_list[0].kwargs["event_type"] == "hitl.gate_decided"
        assert audit.await_args_list[-1].kwargs["event_type"] == "hitl.gate_superseded"
        payload = audit.await_args.kwargs["payload_json"]
        assert payload["was_claimed"] is True
        assert payload["released_claimant"] == str(CLAIMANT_ID)

    @patch("farna.core.hitl_manager.gate_coalescing.append_audit_event", new_callable=AsyncMock)
    async def test_claimed_supersede_skips_on_a_concurrent_decision(self, audit: AsyncMock) -> None:
        """A concurrent decision landing between scan and close-out (rowcount 0)
        skips the supersede — the live decision is never clobbered."""
        session = _CoalesceSession(
            run_row=_run_row(_payload(), HASH_B),
            candidates=[(_claimed_claim(), _payload())],
            supersede_rowcount=0,
        )
        outcome = await evaluate_gate_coalescing(session, run_id=RUN_ID, review_id=GATE, pipeline_id=PIPELINE_ID, org_id=ORG_ID)
        assert outcome == "raise"
        # Only the guarded close-out attempt ran; the un-park never fired.
        assert len(session.statements) == 4
        audit.assert_not_awaited()


class TestCrossSnapshotRevisionBinding:
    """FAR-3694: the coalescing revision binds the run's frozen governance
    content, not the snapshot row identity.

    Two distinct snapshot rows (different ids and versions) with identical
    governance content must reuse the open gate; a governance change must NOT
    reuse it; a missing/NULL revision never compares equal.
    """

    @patch("farna.core.hitl_manager.gate_coalescing.append_audit_event", new_callable=AsyncMock)
    async def test_distinct_snapshot_rows_with_identical_governance_reuse_the_open_gate(self, audit: AsyncMock) -> None:
        old_claim = _open_claim()
        assert old_claim.revision == revision_for_snapshot(HASH_A, _GOVERNANCE_SNAPSHOT_A)
        assert _GOVERNANCE_SNAPSHOT_A.id != _GOVERNANCE_SNAPSHOT_B.id
        assert _GOVERNANCE_SNAPSHOT_A.snapshot_version != _GOVERNANCE_SNAPSHOT_B.snapshot_version
        session = _CoalesceSession(
            run_row=_run_row(_payload(), HASH_A, _GOVERNANCE_SNAPSHOT_B),
            candidates=[(old_claim, _payload())],
        )
        outcome = await evaluate_gate_coalescing(session, run_id=RUN_ID, review_id=GATE, pipeline_id=PIPELINE_ID, org_id=ORG_ID)
        assert outcome == "reuse"
        assert len(session.statements) == 3
        audit.assert_awaited_once()
        assert audit.await_args.kwargs["event_type"] == "hitl.gate_coalesced"

    @patch("farna.core.hitl_manager.gate_coalescing.append_audit_event", new_callable=AsyncMock)
    async def test_changed_governance_content_does_not_reuse(self, audit: AsyncMock) -> None:
        old_claim = _open_claim()
        session = _CoalesceSession(
            run_row=_run_row(_payload(), HASH_A, _CHANGED_GOVERNANCE_SNAPSHOT),
            candidates=[(old_claim, _payload())],
        )
        outcome = await evaluate_gate_coalescing(session, run_id=RUN_ID, review_id=GATE, pipeline_id=PIPELINE_ID, org_id=ORG_ID)
        assert outcome == "raise"
        assert len(session.statements) == 5
        assert audit.await_args_list[0].kwargs["event_type"] == "hitl.gate_decided"
        assert audit.await_args_list[-1].kwargs["event_type"] == "hitl.gate_superseded"

    @patch("farna.core.hitl_manager.gate_coalescing.append_audit_event", new_callable=AsyncMock)
    async def test_claim_without_bound_revision_never_reuses(self, audit: AsyncMock) -> None:
        old_claim = _open_claim()
        old_claim.revision = None
        session = _CoalesceSession(
            run_row=_run_row(_payload(), HASH_A, _GOVERNANCE_SNAPSHOT_B),
            candidates=[(old_claim, _payload())],
        )
        outcome = await evaluate_gate_coalescing(session, run_id=RUN_ID, review_id=GATE, pipeline_id=PIPELINE_ID, org_id=ORG_ID)
        assert outcome == "raise"
        assert len(session.statements) == 5
        assert audit.await_args_list[-1].kwargs["event_type"] == "hitl.gate_superseded"

    @patch("farna.core.hitl_manager.gate_coalescing.append_audit_event", new_callable=AsyncMock)
    async def test_missing_snapshot_never_reuses(self, audit: AsyncMock) -> None:
        old_claim = _open_claim()
        session = _CoalesceSession(
            run_row=_run_row(_payload(), HASH_A, None),
            candidates=[(old_claim, _payload())],
        )
        outcome = await evaluate_gate_coalescing(session, run_id=RUN_ID, review_id=GATE, pipeline_id=PIPELINE_ID, org_id=ORG_ID)
        assert outcome == "raise"
        assert len(session.statements) == 5
        assert audit.await_args_list[-1].kwargs["event_type"] == "hitl.gate_superseded"

    @patch("farna.core.hitl_manager.gate_coalescing.append_audit_event", new_callable=AsyncMock)
    async def test_postgres_candidate_scan_reuses_for_identical_governance(self, audit: AsyncMock) -> None:
        old_claim = _open_claim()
        session = _CoalesceSession(
            run_row=_run_row(_payload(), HASH_A, _GOVERNANCE_SNAPSHOT_B),
            candidates=[(old_claim,)],
            dialect="postgresql",
        )
        outcome = await evaluate_gate_coalescing(session, run_id=RUN_ID, review_id=GATE, pipeline_id=PIPELINE_ID, org_id=ORG_ID)
        assert outcome == "reuse"
        assert len(session.statements) == 4
        audit.assert_awaited_once()
        assert audit.await_args.kwargs["event_type"] == "hitl.gate_coalesced"

    @patch("farna.core.hitl_manager.gate_coalescing.append_audit_event", new_callable=AsyncMock)
    async def test_postgres_candidate_scan_supersedes_on_governance_change(self, audit: AsyncMock) -> None:
        old_claim = _open_claim()
        session = _CoalesceSession(
            run_row=_run_row(_payload(), HASH_A, _CHANGED_GOVERNANCE_SNAPSHOT),
            candidates=[(old_claim,)],
            dialect="postgresql",
        )
        outcome = await evaluate_gate_coalescing(session, run_id=RUN_ID, review_id=GATE, pipeline_id=PIPELINE_ID, org_id=ORG_ID)
        assert outcome == "raise"
        assert len(session.statements) == 6
        assert audit.await_args_list[-1].kwargs["event_type"] == "hitl.gate_superseded"
