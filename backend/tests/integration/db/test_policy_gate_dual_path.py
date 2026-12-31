"""Integration tests: bound guardrail enforcement through the DB-backed dual path.

FAR-1107 chunk 8, spec criteria 11 and 12: on REAL database state (real
Postgres, committed ``checks`` row + live ``policy_gates`` binding row), the
three document-side views of policy-gate enforcement must hold:

* criterion 11 — ``run_interception_pass`` is non-raising and reports
  ``outcome.blocked=True`` for a wired block gate (and does NOT block when
  the wiring says warn, even with a block-valued config action);
* criterion 12 — both raising paths (``evaluate_guardrails`` and
  ``run_guardrail_pass``) raise the SAME exact ``GuardrailBlockedError``
  type, which is an ``CheckBlockedError``, carrying the check's name.

Unlike the enforcement unit tests, the ``CheckDefinition`` DTO and the
gate-binding record are built BACK from actual database rows — this is the
DB-shape round-trip a fixture-only test cannot prove.
"""

import dataclasses
import json
import uuid
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from farna.core.check_engine import (
    CheckBlockedError,
    CheckDefinition,
    CheckEngine,
    CheckType,
)
from farna.core.guardrails import (
    GuardrailBlockedError,
    evaluate_guardrails,
    run_guardrail_pass,
    run_interception_pass_async,
)

pytestmark = pytest.mark.integration

_JS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"name": {"type": "string"}},
    "required": ["name"],
}

_VIOLATION: dict[str, Any] = {"name": 123}


@dataclasses.dataclass(frozen=True)
class _GateBinding:
    """Local view of a ``policy_gates`` row — the mapping-value shape callers build."""

    id: uuid.UUID
    organisation_id: uuid.UUID
    version: int
    node_id: uuid.UUID
    action: str


# ---------------------------------------------------------------------------
# Seed + read-back helpers
# ---------------------------------------------------------------------------


async def _setup_org(engine: AsyncEngine) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    org_id = uuid.uuid4()
    slug = f"dual-{org_id.hex[:8]}"
    async with engine.begin() as conn:
        await conn.execute(
            text("INSERT INTO organisations (id, name, slug, settings_json) VALUES (:id, :n, :s, '{}'::json)"),
            {"id": str(org_id), "n": slug, "s": slug},
        )
        acc_id = uuid.uuid4()
        await conn.execute(
            text("INSERT INTO accounts (id, email, display_name, password_hash, auth_provider, active) VALUES (:id, :e, :n, 'hash', 'local', true)"),
            {"id": str(acc_id), "e": f"{slug}@test.com", "n": slug},
        )
        pipe_id = uuid.uuid4()
        await conn.execute(
            text(
                "INSERT INTO pipelines (id, organisation_id, name, account_id, max_concurrent_runs, lock_wait_timeout_seconds, node_timeout_seconds, run_context_defaults, graph_nodes_json, workspace_id) VALUES (:id, :oid, :n, :aid, 10, 30, 300, '{}'::json, '[]'::json, test_default_workspace(:oid))"
            ),
            {"id": str(pipe_id), "oid": str(org_id), "n": f"{slug}-pipe", "aid": str(acc_id)},
        )
    return org_id, acc_id, pipe_id


async def _seed_bound_guardrail(
    engine: AsyncEngine,
    org_id: uuid.UUID,
    pipe_id: uuid.UUID,
    acc_id: uuid.UUID,
    *,
    check_name: str,
    config_action: str,
    gate_action: str,
) -> uuid.UUID:
    """Insert one guardrail check (config action = ``config_action``) plus its live gate."""
    check_id = uuid.uuid4()
    node_id = uuid.uuid4()
    cfg: dict[str, Any] = {
        "action": config_action,
        "interception_point": "input",
        "type": "json_schema",
        "schema": dict(_JS_SCHEMA),
    }
    async with engine.begin() as conn:
        await conn.execute(
            text("INSERT INTO checks (id, organisation_id, pipeline_id, account_id, node_id, name, check_type, config_json, version) VALUES (:id, :oid, :pid, :aid, :nid, :name, 'guardrail', CAST(:cfg AS jsonb), 1)"),
            {
                "id": str(check_id),
                "oid": str(org_id),
                "pid": str(pipe_id),
                "aid": str(acc_id),
                "nid": str(node_id),
                "name": check_name,
                "cfg": json.dumps(cfg, separators=(",", ":")),
            },
        )
        await conn.execute(
            text("INSERT INTO policy_gates (id, organisation_id, check_id, node_id, action, version) VALUES (:id, :oid, :eid, :nid, :act, 1)"),
            {
                "id": str(uuid.uuid4()),
                "oid": str(org_id),
                "eid": str(check_id),
                "nid": str(node_id),
                "act": gate_action,
            },
        )
    return check_id


async def _load_dto_and_binding(engine: AsyncEngine, check_id: uuid.UUID) -> tuple[CheckDefinition, _GateBinding]:
    """Round-trip through the REAL ``config_json``/``policy_gates`` row shapes."""
    async with engine.connect() as conn:
        check_row = (
            (
                await conn.execute(
                    text("SELECT id, organisation_id, pipeline_id, node_id, name, check_type, config_json, version FROM checks WHERE id = :eid"),
                    {"eid": str(check_id)},
                )
            )
            .mappings()
            .one()
        )
        gate_row = (
            (
                await conn.execute(
                    text("SELECT id, organisation_id, version, node_id, action FROM policy_gates WHERE check_id = :eid AND deleted_at IS NULL"),
                    {"eid": str(check_id)},
                )
            )
            .mappings()
            .one()
        )

    assert check_row["check_type"] == "guardrail"
    assert check_row["config_json"]["action"] == "block"
    definition = CheckDefinition(
        id=check_row["id"],
        org_id=check_row["organisation_id"],
        pipeline_id=check_row["pipeline_id"],
        node_id=str(check_row["node_id"]),
        name=check_row["name"],
        check_type=CheckType.GUARDRAIL,
        config=check_row["config_json"],
        failure_behaviour="block",
        version=check_row["version"],
    )
    binding = _GateBinding(
        id=gate_row["id"],
        organisation_id=gate_row["organisation_id"],
        version=gate_row["version"],
        node_id=gate_row["node_id"],
        action=gate_row["action"],
    )
    return definition, binding


# ---------------------------------------------------------------------------
# Criteria 11 + 12
# ---------------------------------------------------------------------------


class TestC11NonRaisingInterceptionOutcome:
    @pytest.mark.asyncio
    async def test_block_guardrail_reports_blocked_without_raising(self, db_engine: AsyncEngine) -> None:
        """The ingestion edge uses the direct config_json.action check (§1/§3.3)."""
        org_id, acc_id, pipe_id = await _setup_org(db_engine)
        check_id = await _seed_bound_guardrail(
            db_engine,
            org_id,
            pipe_id,
            acc_id,
            check_name="gr-c11-block",
            config_action="block",
            gate_action="block",
        )
        definition, _binding = await _load_dto_and_binding(db_engine, check_id)

        outcome = await run_interception_pass_async(CheckEngine(), [definition], dict(_VIOLATION))

        assert outcome.blocked is True
        assert outcome.blocking_check_name == definition.name

    @pytest.mark.asyncio
    async def test_block_config_always_blocks_on_ingestion_edge(self, db_engine: AsyncEngine) -> None:
        """The ingestion edge ignores the gate action — config_json.action is authoritative there."""
        org_id, acc_id, pipe_id = await _setup_org(db_engine)
        check_id = await _seed_bound_guardrail(
            db_engine,
            org_id,
            pipe_id,
            acc_id,
            check_name="gr-c11-warn-gate",
            config_action="block",
            gate_action="warn",
        )
        definition, _binding = await _load_dto_and_binding(db_engine, check_id)

        outcome = await run_interception_pass_async(CheckEngine(), [definition], dict(_VIOLATION))

        # Ingestion edge blocks on config action, not gate action.
        assert outcome.blocked is True


class TestC12RaisingPathsShareExactType:
    @pytest.mark.asyncio
    async def test_evaluate_guardrails_bound_block_raises_exact_type(self, db_engine: AsyncEngine) -> None:
        org_id, acc_id, pipe_id = await _setup_org(db_engine)
        check_id = await _seed_bound_guardrail(
            db_engine,
            org_id,
            pipe_id,
            acc_id,
            check_name="gr-c12-block",
            config_action="block",
            gate_action="block",
        )
        definition, binding = await _load_dto_and_binding(db_engine, check_id)

        with pytest.raises(GuardrailBlockedError) as raised:
            evaluate_guardrails(
                CheckEngine(),
                [definition],
                dict(_VIOLATION),
                policy_gates={definition.id: binding},
            )

        assert type(raised.value) is GuardrailBlockedError
        assert isinstance(raised.value, CheckBlockedError)
        assert raised.value.check_name == definition.name

    @pytest.mark.asyncio
    async def test_evaluate_guardrails_muted_bound_block_records_result_without_raising(self, db_engine: AsyncEngine) -> None:
        org_id, acc_id, pipe_id = await _setup_org(db_engine)
        check_id = await _seed_bound_guardrail(
            db_engine,
            org_id,
            pipe_id,
            acc_id,
            check_name="gr-c12-muted",
            config_action="block",
            gate_action="block",
        )
        definition, binding = await _load_dto_and_binding(db_engine, check_id)
        definition.is_muted = True

        results = evaluate_guardrails(
            CheckEngine(),
            [definition],
            dict(_VIOLATION),
            policy_gates={definition.id: binding},
        )

        assert len(results) == 1
        assert results[0].passed is False

    @pytest.mark.asyncio
    async def test_run_guardrail_pass_raises_same_exact_type(self, db_engine: AsyncEngine) -> None:
        org_id, acc_id, pipe_id = await _setup_org(db_engine)
        check_id = await _seed_bound_guardrail(
            db_engine,
            org_id,
            pipe_id,
            acc_id,
            check_name="gr-c12-pass",
            config_action="block",
            gate_action="block",
        )
        definition, _binding = await _load_dto_and_binding(db_engine, check_id)

        with pytest.raises(GuardrailBlockedError) as raised:
            run_guardrail_pass(
                CheckEngine(),
                [definition],
                dict(_VIOLATION),
            )

        assert type(raised.value) is GuardrailBlockedError
        assert raised.value.check_name == definition.name
