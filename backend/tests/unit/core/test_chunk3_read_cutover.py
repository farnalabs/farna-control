"""Chunk-3 read-cutover acceptance tests (FAR-1100, spec §8 criteria 11/12/13/18).

Pure-unit coverage of the executor's check-definition read path after the
cutover to ``checks`` + ``policy_gates``:

* **Criterion 11** — ``_load_check_defs_for_pipeline`` issues its SELECT against
  the ``checks`` table (joined to ``policy_gates``), NOT ``check_definitions``.
* **Criterion 12** — ``_build_check_defs_by_node`` constructs the
  ``CheckDefDTO`` from an ``(Check, PolicyGate)`` row pair: ``failure_behaviour``
  from ``PolicyGate.action``, ``check_type`` from ``Check.check_type``, ``config``
  from ``Check.config_json``.
* **Criterion 13** — ``CheckEngine.evaluate()`` honours the policy action
  carried on the DTO: ``block`` raises ``CheckBlockedError`` on failure,
  ``warn`` does not.
* **Criterion 18** — the backfill violation-inventory mechanism is exercised
  via ``validate_binding``: candidate rows passing the migration's filter
  (live, node-scoped, non-guardrail) validate clean, and each excluded shape
  raises with the expected exclusion name (collected, never short-circuited).
  Guardrail-type Checks bind normally after chunk 8 retired exclusion 3.
"""

import uuid
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from sqlalchemy import select

from farna.core.check_engine import CheckBlockedError, CheckEngine
from farna.core.check_engine.policy_gate import PolicyGateBindingViolationError, validate_binding
from farna.core.pipeline_engine.check_persist_order import CheckDefDTO
from farna.db.models.check import Check
from farna.db.models.policy_gate import PolicyGate

# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


def _make_check_row(
    *,
    check_id: uuid.UUID | None = None,
    node_id: uuid.UUID | None = None,
    name: str = "node-check",
    check_type: str = "regex",
    config_json: dict | None = None,
    pass_threshold: float | None = None,
    suite_id: str | None = None,
    version: int = 1,
    pipeline_id: uuid.UUID | None = None,
) -> MagicMock:
    """A mock ``Check`` ORM row exposing the attributes the executor reads."""
    row = MagicMock()
    row.id = check_id or uuid4()
    row.node_id = node_id
    row.name = name
    row.check_type = check_type
    row.config_json = config_json if config_json is not None else {"pattern": "x", "field": "out"}
    row.pass_threshold = pass_threshold
    row.suite_id = suite_id
    row.version = version
    row.pipeline_id = pipeline_id or uuid4()
    row.organisation_id = uuid4()
    return row


def _make_policy_gate_row(*, action: str = "warn", node_id: uuid.UUID | None = None) -> MagicMock:
    """A mock ``PolicyGate`` ORM row exposing the attributes the executor reads."""
    gate = MagicMock()
    gate.action = action
    gate.node_id = node_id or uuid4()
    gate.deleted_at = None
    return gate


# ---------------------------------------------------------------------------
# Criterion 11 — the loader reads checks + policy_gates, not check_definitions
# ---------------------------------------------------------------------------


class TestLoadCheckDefsReadsChecks:
    async def test_loader_selects_from_checks_and_policy_gates(self) -> None:
        """The loading query's FROM clause is ``checks LEFT OUTER JOIN
        policy_gates`` — ``check_definitions`` must not appear anywhere in the
        compiled statement (that table is dead data after the cutover)."""
        from farna.core.pipeline_engine.executor import PipelineExecutor

        session = AsyncMock()
        result = MagicMock()
        result.all.return_value = []
        session.execute = AsyncMock(return_value=result)

        executor = PipelineExecutor(MagicMock())
        await executor._load_check_defs_for_pipeline(session, uuid4())

        stmt = session.execute.call_args[0][0]
        compiled = str(stmt)
        assert "checks" in compiled, f"loading query must read from checks, got: {compiled}"
        assert "policy_gates" in compiled, f"loading query must outer-join policy_gates, got: {compiled}"
        assert "check_definitions" not in compiled, f"loading query must NOT reference check_definitions after the cutover, got: {compiled}"

    async def test_loader_selects_check_and_policy_gate_entities(self) -> None:
        """The SELECT projects ``(Check, PolicyGate)`` entity pairs — the row
        shape ``_build_check_defs_by_node`` consumes."""
        from farna.core.pipeline_engine.executor import PipelineExecutor

        session = AsyncMock()
        result = MagicMock()
        result.all.return_value = []
        session.execute = AsyncMock(return_value=result)

        executor = PipelineExecutor(MagicMock())
        await executor._load_check_defs_for_pipeline(session, uuid4())

        stmt: select = session.execute.call_args[0][0]
        selected_types = {d["type"] for d in stmt.column_descriptions}
        assert selected_types == {Check, PolicyGate}

    async def test_loader_filters_node_scoped_live_checks(self) -> None:
        """The WHERE clause keeps the live node-scoped filters: node_id
        IS NOT NULL and deleted_at IS NULL (soft-deleted Checks never load)."""
        from farna.core.pipeline_engine.executor import PipelineExecutor

        session = AsyncMock()
        result = MagicMock()
        result.all.return_value = []
        session.execute = AsyncMock(return_value=result)

        executor = PipelineExecutor(MagicMock())
        await executor._load_check_defs_for_pipeline(session, uuid4())

        stmt = session.execute.call_args[0][0]
        where_sql = str(stmt.whereclause) if stmt.whereclause is not None else ""
        assert "node_id" in where_sql, f"loading query must filter on node_id, got: {where_sql}"
        assert "IS NOT NULL" in where_sql, f"loading query must filter node_id IS NOT NULL, got: {where_sql}"
        assert "deleted_at" in where_sql, f"loading query must filter deleted_at IS NULL, got: {where_sql}"

    async def test_loader_returns_row_pairs_unchanged(self) -> None:
        """The loader returns the raw ``(Check, PolicyGate | None)`` tuples —
        the gate is None when no live gate exists (outer join)."""
        from farna.core.pipeline_engine.executor import PipelineExecutor

        check_row = _make_check_row(node_id=uuid4())
        gate_row = _make_policy_gate_row(action="block")
        session = AsyncMock()
        result = MagicMock()
        result.all.return_value = [(check_row, gate_row)]
        session.execute = AsyncMock(return_value=result)

        executor = PipelineExecutor(MagicMock())
        rows = await executor._load_check_defs_for_pipeline(session, uuid4())

        assert rows == [(check_row, gate_row)]


# ---------------------------------------------------------------------------
# Criterion 12 — DTO built from Check + PolicyGate
# ---------------------------------------------------------------------------


class TestBuildCheckDefsByNodeFromCheckAndGate:
    def test_failure_behaviour_comes_from_policy_gate_action(self) -> None:
        """Criterion 12: ``failure_behaviour`` on the DTO is populated from
        ``PolicyGate.action`` — a ``block`` gate yields a ``block`` DTO."""
        from farna.core.pipeline_engine.executor import PipelineExecutor

        node_id = uuid4()
        rows = [(_make_check_row(node_id=node_id), _make_policy_gate_row(action="block"))]

        by_node = PipelineExecutor._build_check_defs_by_node(rows, uuid4(), uuid4())

        assert by_node[str(node_id)][0].failure_behaviour == "block"

    def test_check_type_and_config_come_from_check_row(self) -> None:
        """Criterion 12: ``check_type`` comes from ``Check.check_type`` and
        ``config`` from ``Check.config_json``."""
        from farna.core.pipeline_engine.executor import PipelineExecutor

        node_id = uuid4()
        check_id = uuid4()
        config = {"pattern": "approved", "field": "summary"}
        rows = [
            (
                _make_check_row(check_id=check_id, node_id=node_id, check_type="regex", config_json=config),
                _make_policy_gate_row(action="warn"),
            )
        ]

        by_node = PipelineExecutor._build_check_defs_by_node(rows, uuid4(), uuid4())

        dto = by_node[str(node_id)][0]
        assert dto.check_type == "regex"
        assert dto.config == config
        assert dto.id == check_id
        assert dto.node_id == str(node_id)

    def test_gate_none_guardrail_check_defaults_to_warn(self) -> None:
        """A guardrail-typed Check has no PolicyGate by design — the DTO keeps
        warn semantics (guardrail block behaviour is guardrail-owned)."""
        from farna.core.pipeline_engine.executor import PipelineExecutor

        node_id = uuid4()
        rows = [(_make_check_row(node_id=node_id, check_type="guardrail"), None)]

        by_node = PipelineExecutor._build_check_defs_by_node(rows, uuid4(), uuid4())

        assert by_node[str(node_id)][0].failure_behaviour == "warn"

    def test_gate_none_non_guardrail_check_downgrades_to_warn(self) -> None:
        """A node-scoped non-guardrail Check without a gate (backfill binding
        rejected) degrades to warn — never crashes, never blocks."""
        from farna.core.pipeline_engine.executor import PipelineExecutor

        node_id = uuid4()
        rows = [(_make_check_row(node_id=node_id, check_type="regex"), None)]

        by_node = PipelineExecutor._build_check_defs_by_node(rows, uuid4(), uuid4())

        assert by_node[str(node_id)][0].failure_behaviour == "warn"

    def test_check_scoped_to_correct_node_key(self) -> None:
        """The DTO lands under the Check's node id key — gate nodes look checks
        up by the graph node id string."""
        from farna.core.pipeline_engine.executor import PipelineExecutor

        node_a = uuid4()
        node_b = uuid4()
        rows = [
            (_make_check_row(node_id=node_a, name="a-check"), _make_policy_gate_row()),
            (_make_check_row(node_id=node_b, name="b-check"), _make_policy_gate_row()),
        ]

        by_node = PipelineExecutor._build_check_defs_by_node(rows, uuid4(), uuid4())

        assert sorted(by_node.keys()) == sorted([str(node_a), str(node_b)])
        assert by_node[str(node_b)][0].name == "b-check"


# ---------------------------------------------------------------------------
# Criterion 13 — CheckEngine honours the policy action carried on the DTO
# ---------------------------------------------------------------------------

_FAILING_OUTPUT = {"greeting": "Hello, World!"}
_FAILING_CONFIG = {"pattern": "zzz-never-matches", "field": "greeting"}


class TestCheckEngineHonoursPolicyAction:
    def test_block_action_raises_check_blocked_error(self) -> None:
        """Criterion 13: a DTO carrying ``failure_behaviour='block'`` (sourced
        from ``PolicyGate.action``) makes ``evaluate()`` raise
        ``CheckBlockedError`` when the check fails."""
        dto = CheckDefDTO(
            id=uuid4(),
            org_id=uuid4(),
            node_id="n1",
            name="block-check",
            check_type="regex",
            config=_FAILING_CONFIG,
            failure_behaviour="block",
        )

        with pytest.raises(CheckBlockedError):
            CheckEngine().evaluate(_FAILING_OUTPUT, dto)

    def test_warn_action_does_not_raise(self) -> None:
        """Criterion 13: the same failing check with ``failure_behaviour='warn'``
        returns the result instead of raising."""
        dto = CheckDefDTO(
            id=uuid4(),
            org_id=uuid4(),
            node_id="n1",
            name="warn-check",
            check_type="regex",
            config=_FAILING_CONFIG,
            failure_behaviour="warn",
        )

        result = CheckEngine().evaluate(_FAILING_OUTPUT, dto)

        assert result.passed is False
        assert result.check_id == dto.id

    def test_block_action_passing_check_does_not_raise(self) -> None:
        """A ``block`` check whose regex matches passes silently — block only
        fires on failure."""
        dto = CheckDefDTO(
            id=uuid4(),
            org_id=uuid4(),
            node_id="n1",
            name="block-check-pass",
            check_type="regex",
            config={"pattern": "Hello", "field": "greeting"},
            failure_behaviour="block",
        )

        result = CheckEngine().evaluate(_FAILING_OUTPUT, dto)

        assert result.passed is True


# ---------------------------------------------------------------------------
# Criterion 18 — violation inventory mechanism (validate_binding contract)
# ---------------------------------------------------------------------------


class TestViolationInventoryMechanism:
    @staticmethod
    def _candidate_fields() -> tuple[dict, dict]:
        """PolicyGate/Check field maps matching the migration's candidate filter
        (live, node-scoped, non-guardrail, same org, same node)."""
        org_id = uuid4()
        node_id = uuid4()
        check_id = uuid4()
        policy_gate_fields = {
            "id": uuid4(),
            "organisation_id": org_id,
            "node_id": node_id,
        }
        check_fields = {
            "id": check_id,
            "organisation_id": org_id,
            "node_id": node_id,
            "check_type": "regex",
            "deleted_at": None,
        }
        return policy_gate_fields, check_fields

    def test_filtered_candidate_rows_pass_validation(self) -> None:
        """Criterion 18 (filter-first contract): every row passing the
        migration's candidate filter validates clean — the recorded inventory
        for a well-formed backfill is empty."""
        policy_gate_fields, check_fields = self._candidate_fields()

        outcome = validate_binding(policy_gate_fields, check_fields)

        assert outcome is None

    def test_guardrail_typed_check_binds_normally(self) -> None:
        """FAR-1107 chunk 8 (§3.4): exclusion 3 retired — guardrail-type
        Checks MAY now bind to Policy Gates.  A same-org, same-node
        guardrail check validates clean: ``validate_binding`` returns None."""
        policy_gate_fields, check_fields = self._candidate_fields()
        check_fields["check_type"] = "guardrail"

        outcome = validate_binding(policy_gate_fields, check_fields)

        assert outcome is None

    def test_suite_scoped_check_violates(self) -> None:
        """A suite-scoped check (node_id NULL) can never carry a PolicyGate."""
        policy_gate_fields, check_fields = self._candidate_fields()
        check_fields["node_id"] = None

        with pytest.raises(PolicyGateBindingViolationError) as exc_info:
            validate_binding(policy_gate_fields, check_fields)

        exclusions = [v["exclusion"] for v in exc_info.value.violations]
        assert exclusions == ["suite_scoped_check"]

    def test_cross_tenancy_violates(self) -> None:
        """A gate and check from different organisations must never bind."""
        policy_gate_fields, check_fields = self._candidate_fields()
        policy_gate_fields["organisation_id"] = uuid4()

        with pytest.raises(PolicyGateBindingViolationError) as exc_info:
            validate_binding(policy_gate_fields, check_fields)

        exclusions = [v["exclusion"] for v in exc_info.value.violations]
        assert exclusions == ["cross_tenancy"]

    def test_node_mismatch_violates(self) -> None:
        """A gate bound to a different node than the check violates the
        node-consistency exclusion."""
        policy_gate_fields, check_fields = self._candidate_fields()
        policy_gate_fields["node_id"] = uuid4()

        with pytest.raises(PolicyGateBindingViolationError) as exc_info:
            validate_binding(policy_gate_fields, check_fields)

        exclusions = [v["exclusion"] for v in exc_info.value.violations]
        assert exclusions == ["node_id_mismatch"]

    def test_all_violations_collected_without_short_circuit(self) -> None:
        """validate_binding collects EVERY violated exclusion in one raise —
        the inventory records the full rejection reason, not the first."""
        policy_gate_fields, check_fields = self._candidate_fields()
        policy_gate_fields["organisation_id"] = uuid4()
        policy_gate_fields["node_id"] = uuid4()

        with pytest.raises(PolicyGateBindingViolationError) as exc_info:
            validate_binding(policy_gate_fields, check_fields)

        exclusions = {v["exclusion"] for v in exc_info.value.violations}
        assert exclusions == {"cross_tenancy", "node_id_mismatch"}
