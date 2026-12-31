"""Integration tests for CheckResult persistence (FAR-971, chunk 2).

Runs against a real Postgres (testcontainers) via the integration session
fixtures.  Verifies that CheckResult columns round-trip correctly, the FK to
checks is enforced, and the persist-before-decide production path
(pipeline_engine.check_persist_order.run_checks_persist_before_decide) writes
rows to the real database before the block/warn decision.

Covers criteria:
  10 -- CheckResult columns match the input data (real Postgres).
  11 -- CheckResult FK to checks is enforced (real Postgres).
  12 -- Blocking check persists result before halting (real run + DB).
  13 -- Warn check persists result and run continues (real run + DB).
"""

import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from farna.core.check_engine import CheckBlockedError, CheckDefinition, CheckType
from farna.core.pipeline_engine.check_persist_order import run_checks_persist_before_decide
from tests.integration.conftest import CheckFixture, insert_check

pytestmark = pytest.mark.integration


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _setup_org(engine: AsyncEngine) -> tuple[uuid.UUID, uuid.UUID]:
    """Insert a fresh org + account and return (org_id, account_id)."""
    org_id = uuid.uuid4()
    slug = f"check-persist-{org_id.hex[:8]}"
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
    return org_id, acc_id


async def _insert_check(
    engine: AsyncEngine,
    org_id: uuid.UUID,
    account_id: uuid.UUID,
    pipeline_id: uuid.UUID,
    node_id: uuid.UUID | None = None,
    name: str | None = None,
) -> uuid.UUID:
    """Insert an ``checks`` row and return its id.

    ``checks`` is the live check-definition store that ``check_results.check_id``
    references (FAR-1100 chunk 3, migration 0254); see ``insert_check`` in the
    integration conftest.
    """
    check_id = uuid.uuid4()
    check_name = name or f"test-check-{check_id.hex[:8]}"
    async with engine.begin() as conn:
        await insert_check(
            conn,
            CheckFixture(
                id=check_id,
                organisation_id=org_id,
                pipeline_id=pipeline_id,
                name=check_name,
                check_type="regex",
                account_id=account_id,
                node_id=node_id,
            ),
        )
    return check_id


async def _insert_pipeline(
    engine: AsyncEngine,
    org_id: uuid.UUID,
    account_id: uuid.UUID,
) -> uuid.UUID:
    """Insert a minimal pipelines row and return its id."""
    pipeline_id = uuid.uuid4()
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO pipelines (id, organisation_id, name, account_id, max_concurrent_runs, lock_wait_timeout_seconds, node_timeout_seconds, run_context_defaults, graph_nodes_json, workspace_id) VALUES (:id, :oid, :n, :aid, 10, 30, 300, '{}'::json, '[]'::json, test_default_workspace(:oid))"
            ),
            {
                "id": str(pipeline_id),
                "oid": str(org_id),
                "n": f"check-persist-pipe-{pipeline_id.hex[:8]}",
                "aid": str(account_id),
            },
        )
    return pipeline_id


async def _insert_run(
    engine: AsyncEngine,
    org_id: uuid.UUID,
    pipeline_id: uuid.UUID,
    snapshot_id: uuid.UUID,
) -> uuid.UUID:
    """Insert a minimal runs row and return its id."""
    run_id = uuid.uuid4()
    async with engine.begin() as conn:
        await conn.execute(
            text("INSERT INTO runs (id, organisation_id, pipeline_id, snapshot_id, langgraph_thread_id, trigger_type, input_hash, run_number) VALUES (:id, :oid, :pid, :sid, :ltid, 'manual', :ih, 1)"),
            {
                "id": str(run_id),
                "oid": str(org_id),
                "pid": str(pipeline_id),
                "sid": str(snapshot_id),
                "ltid": str(uuid.uuid4()),
                "ih": "0" * 64,
            },
        )
    return run_id


async def _insert_snapshot(
    engine: AsyncEngine,
    org_id: uuid.UUID,
    pipeline_id: uuid.UUID,
) -> uuid.UUID:
    """Insert a minimal pipeline_snapshots row and return its id."""
    snapshot_id = uuid.uuid4()
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO pipeline_snapshots "
                "(id, pipeline_id, organisation_id, snapshot_version, "
                "graph_json, connector_bindings_json, schema_pins_json, "
                "prompt_pins_json, model_backend_pins_json, "
                "run_context_defaults, config_json) "
                "VALUES (:id, :pid, :oid, 1, '{}'::json, '[]'::json, "
                "'[]'::json, '[]'::json, '[]'::json, '{}'::json, '{}'::json)"
            ),
            {"id": str(snapshot_id), "pid": str(pipeline_id), "oid": str(org_id)},
        )
    return snapshot_id


# ---------------------------------------------------------------------------
# Criterion 10: CheckResult columns match the input data (real Postgres)
# ---------------------------------------------------------------------------


class TestC10CheckResultColumnRoundTrip:
    @pytest.mark.asyncio
    async def test_all_columns_round_trip(self, db_engine: AsyncEngine) -> None:
        """Persist an CheckResult and read it back; every column must match."""
        org_id, acc_id = await _setup_org(db_engine)
        pipeline_id = await _insert_pipeline(db_engine, org_id, acc_id)
        snapshot_id = await _insert_snapshot(db_engine, org_id, pipeline_id)
        run_id = await _insert_run(db_engine, org_id, pipeline_id, snapshot_id)
        node_id = uuid.uuid4()
        check_id = await _insert_check(db_engine, org_id, acc_id, pipeline_id, node_id)

        check_result_id = uuid.uuid4()
        expected_version = 3
        expected_passed = False
        expected_outcome = "fail"
        expected_score = 0.42
        expected_detail = "chunk-2-persistence-test"

        async with db_engine.begin() as conn:
            await conn.execute(
                text("INSERT INTO check_results (id, organisation_id, run_id, node_id, check_id, check_definition_version, passed, outcome, score, detail) VALUES (:id, :oid, :rid, :nid, :eid, :edv, :p, :o, :s, :d)"),
                {
                    "id": str(check_result_id),
                    "oid": str(org_id),
                    "rid": str(run_id),
                    "nid": str(node_id),
                    "eid": str(check_id),
                    "edv": expected_version,
                    "p": expected_passed,
                    "o": expected_outcome,
                    "s": expected_score,
                    "d": expected_detail,
                },
            )

        # Read back
        async with db_engine.connect() as conn:
            result = await conn.execute(
                text("SELECT organisation_id, run_id, node_id, check_id, check_definition_version, passed, outcome, score, detail FROM check_results WHERE id = :id"),
                {"id": str(check_result_id)},
            )
            row = result.fetchone()

        assert row is not None, "CheckResult row not found after INSERT"

        assert uuid.UUID(str(row[0])) == org_id, "organisation_id mismatch"
        assert uuid.UUID(str(row[1])) == run_id, "run_id mismatch"
        assert uuid.UUID(str(row[2])) == node_id, "node_id mismatch"
        assert uuid.UUID(str(row[3])) == check_id, "check_id mismatch"
        assert row[4] == expected_version, "check_definition_version mismatch"
        assert row[5] is expected_passed, "passed mismatch"
        assert row[6] == expected_outcome, "outcome mismatch"
        assert abs(float(row[7]) - expected_score) < 1e-6, "score mismatch"
        assert row[8] == expected_detail, "detail mismatch"

    @pytest.mark.asyncio
    async def test_null_optional_columns(self, db_engine: AsyncEngine) -> None:
        """Nullable columns (score, detail) are stored as NULL when run_id is set.

        Note: run_id is NOT nullable in practice (the ck_check_results_run_xor_suite
        CHECK constraint requires exactly one of run_id or suite_run_id to be set).
        We test the other nullable columns: score and detail.
        """
        org_id, acc_id = await _setup_org(db_engine)
        pipeline_id = await _insert_pipeline(db_engine, org_id, acc_id)
        snapshot_id = await _insert_snapshot(db_engine, org_id, pipeline_id)
        run_id = await _insert_run(db_engine, org_id, pipeline_id, snapshot_id)
        node_id = uuid.uuid4()
        check_id = await _insert_check(db_engine, org_id, acc_id, pipeline_id, node_id)

        check_result_id = uuid.uuid4()
        async with db_engine.begin() as conn:
            await conn.execute(
                text("INSERT INTO check_results (id, organisation_id, run_id, check_id, passed, outcome) VALUES (:id, :oid, :rid, :eid, true, 'pass')"),
                {
                    "id": str(check_result_id),
                    "oid": str(org_id),
                    "rid": str(run_id),
                    "eid": str(check_id),
                },
            )

        async with db_engine.connect() as conn:
            result = await conn.execute(
                text("SELECT score, detail FROM check_results WHERE id = :id"),
                {"id": str(check_result_id)},
            )
            row = result.fetchone()

        assert row is not None, "CheckResult row not found after INSERT"
        assert row[0] is None, "score should be NULL"
        assert row[1] is None, "detail should be NULL"


# ---------------------------------------------------------------------------
# Criterion 11: CheckResult FK to checks is enforced (real Postgres)
# ---------------------------------------------------------------------------


class TestC11CheckResultFKEnforcement:
    @pytest.mark.asyncio
    async def test_insert_rejected_for_nonexistent_check_id(self, db_engine: AsyncEngine) -> None:
        """Inserting an CheckResult referencing a non-existent check_id is rejected."""
        org_id, acc_id = await _setup_org(db_engine)
        pipeline_id = await _insert_pipeline(db_engine, org_id, acc_id)
        snapshot_id = await _insert_snapshot(db_engine, org_id, pipeline_id)
        run_id = await _insert_run(db_engine, org_id, pipeline_id, snapshot_id)

        fake_check_id = uuid.uuid4()

        with pytest.raises(IntegrityError):
            async with db_engine.begin() as conn:
                await conn.execute(
                    text("INSERT INTO check_results (id, organisation_id, run_id, check_id, passed, outcome) VALUES (:id, :oid, :rid, :eid, true, 'pass')"),
                    {
                        "id": str(uuid.uuid4()),
                        "oid": str(org_id),
                        "rid": str(run_id),
                        "eid": str(fake_check_id),
                    },
                )


# ---------------------------------------------------------------------------
# Criterion 12: Blocking check persists result before halting (real run + DB)
#
# Calls the PRODUCTION path (run_checks_persist_before_decide) against real
# Postgres.  A blocking check with failure_behaviour='block' that fails
# MUST:  (a) raise CheckBlockedError, AND (b) have its CheckResult row
# persisted with passed=False.
# ---------------------------------------------------------------------------


class TestC12BlockingCheckPersistsBeforeHalting:
    @pytest.mark.asyncio
    async def test_blocking_check_persists_result_then_raises(self, db_engine: AsyncEngine) -> None:
        """Criterion 12: a blocking check that fails persists its CheckResult
        row with passed=False BEFORE raising CheckBlockedError."""
        org_id, acc_id = await _setup_org(db_engine)
        pipeline_id = await _insert_pipeline(db_engine, org_id, acc_id)
        snapshot_id = await _insert_snapshot(db_engine, org_id, pipeline_id)
        run_id = await _insert_run(db_engine, org_id, pipeline_id, snapshot_id)
        node_id = str(uuid.uuid4())

        # Insert a real ``checks`` row; the DTO below carries failure_behaviour
        check_id = await _insert_check(
            db_engine,
            org_id,
            acc_id,
            pipeline_id,
            uuid.UUID(node_id),
            name="block-fail-check",
        )

        check_def = CheckDefinition(
            id=check_id,
            org_id=org_id,
            pipeline_id=pipeline_id,
            node_id=node_id,
            name="block-fail-check",
            check_type=CheckType.REGEX,
            config={"pattern": "^NEVER_MATCH$", "field": "content"},
            failure_behaviour="block",
            version=1,
        )

        session_factory = async_sessionmaker(db_engine, expire_on_commit=False, autobegin=False)

        # The check target — content that does NOT match the regex
        check_target = {"content": "some output that will not match"}

        with pytest.raises(CheckBlockedError) as exc_info:
            await run_checks_persist_before_decide(
                check_defs=[check_def],
                resolve_check_target=lambda _ed: check_target,
                resolve_model_judge=lambda _ed: None,
                run_id=run_id,
                org_id=org_id,
                session_factory=session_factory,
                node_id=node_id,
            )

        assert exc_info.value.check_name == "block-fail-check"

        # Verify the CheckResult row WAS persisted to the real DB
        async with db_engine.connect() as conn:
            result = await conn.execute(
                text("SELECT check_id, passed, score FROM check_results WHERE run_id = :rid AND check_id = :eid"),
                {"rid": str(run_id), "eid": str(check_id)},
            )
            row = result.fetchone()

        assert row is not None, "CheckResult row must exist after blocking check — persist-before-decide violated"
        assert uuid.UUID(str(row[0])) == check_id, "check_id mismatch"
        assert row[1] is False, f"passed must be False for a failing block check, got {row[1]}"

    @pytest.mark.asyncio
    async def test_blocking_check_persists_even_when_subsequent_check_would_also_block(self, db_engine: AsyncEngine) -> None:
        """Criterion 12 (two checks): the first blocking check's result is
        persisted even though the function raises CheckBlockedError on that
        check — the second check is never reached."""
        org_id, acc_id = await _setup_org(db_engine)
        pipeline_id = await _insert_pipeline(db_engine, org_id, acc_id)
        snapshot_id = await _insert_snapshot(db_engine, org_id, pipeline_id)
        run_id = await _insert_run(db_engine, org_id, pipeline_id, snapshot_id)
        node_id = str(uuid.uuid4())

        check_id_1 = await _insert_check(
            db_engine,
            org_id,
            acc_id,
            pipeline_id,
            uuid.UUID(node_id),
            name="first-block",
        )
        check_id_2 = await _insert_check(
            db_engine,
            org_id,
            acc_id,
            pipeline_id,
            uuid.UUID(node_id),
            name="second-block",
        )

        check_defs = [
            CheckDefinition(
                id=check_id_1,
                org_id=org_id,
                pipeline_id=pipeline_id,
                node_id=node_id,
                name="first-block",
                check_type=CheckType.REGEX,
                config={"pattern": "^NEVER_MATCH$", "field": "content"},
                failure_behaviour="block",
                version=1,
            ),
            CheckDefinition(
                id=check_id_2,
                org_id=org_id,
                pipeline_id=pipeline_id,
                node_id=node_id,
                name="second-block",
                check_type=CheckType.REGEX,
                config={"pattern": "^NEVER_MATCH$", "field": "content"},
                failure_behaviour="block",
                version=1,
            ),
        ]

        session_factory = async_sessionmaker(db_engine, expire_on_commit=False, autobegin=False)

        with pytest.raises(CheckBlockedError) as exc_info:
            await run_checks_persist_before_decide(
                check_defs=check_defs,
                resolve_check_target=lambda _ed: {"content": "no match"},
                resolve_model_judge=lambda _ed: None,
                run_id=run_id,
                org_id=org_id,
                session_factory=session_factory,
                node_id=node_id,
            )

        # First check raised the block
        assert exc_info.value.check_name == "first-block"

        # Only the first check's result was persisted (second was never reached)
        async with db_engine.connect() as conn:
            result = await conn.execute(
                text("SELECT check_id FROM check_results WHERE run_id = :rid ORDER BY check_id"),
                {"rid": str(run_id)},
            )
            rows = result.fetchall()

        assert len(rows) == 1, f"Only the first check should be persisted, got {len(rows)}"
        assert uuid.UUID(str(rows[0][0])) == check_id_1


# ---------------------------------------------------------------------------
# Criterion 13: Warn check persists result and run continues (real run + DB)
#
# Calls the PRODUCTION path (run_checks_persist_before_decide) against real
# Postgres.  A warn check with failure_behaviour='warn' that fails MUST:
#   (a) NOT raise any exception (run continues), AND
#   (b) have its CheckResult row persisted with passed=False.
# ---------------------------------------------------------------------------


class TestC13WarnCheckPersistsResultAndRunContinues:
    @pytest.mark.asyncio
    async def test_warn_check_persists_result_and_does_not_raise(self, db_engine: AsyncEngine) -> None:
        """Criterion 13: a warn check that fails persists its CheckResult row
        with passed=False and does NOT raise CheckBlockedError."""
        org_id, acc_id = await _setup_org(db_engine)
        pipeline_id = await _insert_pipeline(db_engine, org_id, acc_id)
        snapshot_id = await _insert_snapshot(db_engine, org_id, pipeline_id)
        run_id = await _insert_run(db_engine, org_id, pipeline_id, snapshot_id)
        node_id = str(uuid.uuid4())

        check_id = await _insert_check(
            db_engine,
            org_id,
            acc_id,
            pipeline_id,
            uuid.UUID(node_id),
            name="warn-fail-check",
        )

        check_def = CheckDefinition(
            id=check_id,
            org_id=org_id,
            pipeline_id=pipeline_id,
            node_id=node_id,
            name="warn-fail-check",
            check_type=CheckType.REGEX,
            config={"pattern": "^NEVER_MATCH$", "field": "content"},
            failure_behaviour="warn",
            version=1,
        )

        session_factory = async_sessionmaker(db_engine, expire_on_commit=False, autobegin=False)

        # Should NOT raise — warn failures are non-blocking
        results = await run_checks_persist_before_decide(
            check_defs=[check_def],
            resolve_check_target=lambda _ed: {"content": "some output that will not match"},
            resolve_model_judge=lambda _ed: None,
            run_id=run_id,
            org_id=org_id,
            session_factory=session_factory,
            node_id=node_id,
        )

        # The function returned results (run continued)
        assert "warn-fail-check" in results
        assert results["warn-fail-check"].passed is False

        # Verify the CheckResult row WAS persisted to the real DB
        async with db_engine.connect() as conn:
            result = await conn.execute(
                text("SELECT check_id, passed, score FROM check_results WHERE run_id = :rid AND check_id = :eid"),
                {"rid": str(run_id), "eid": str(check_id)},
            )
            row = result.fetchone()

        assert row is not None, "CheckResult row must exist after warn check — persist-before-decide violated"
        assert uuid.UUID(str(row[0])) == check_id, "check_id mismatch"
        assert row[1] is False, f"passed must be False for a failing warn check, got {row[1]}"

    @pytest.mark.asyncio
    async def test_warn_check_persists_then_next_check_runs(self, db_engine: AsyncEngine) -> None:
        """Criterion 13 (two checks): a failing warn check persists its result
        and the next check still runs and persists."""
        org_id, acc_id = await _setup_org(db_engine)
        pipeline_id = await _insert_pipeline(db_engine, org_id, acc_id)
        snapshot_id = await _insert_snapshot(db_engine, org_id, pipeline_id)
        run_id = await _insert_run(db_engine, org_id, pipeline_id, snapshot_id)
        node_id = str(uuid.uuid4())

        check_id_warn = await _insert_check(
            db_engine,
            org_id,
            acc_id,
            pipeline_id,
            uuid.UUID(node_id),
            name="warn-fail",
        )
        check_id_pass = await _insert_check(
            db_engine,
            org_id,
            acc_id,
            pipeline_id,
            uuid.UUID(node_id),
            name="pass-check",
        )

        check_defs = [
            CheckDefinition(
                id=check_id_warn,
                org_id=org_id,
                pipeline_id=pipeline_id,
                node_id=node_id,
                name="warn-fail",
                check_type=CheckType.REGEX,
                config={"pattern": "^NEVER_MATCH$", "field": "content"},
                failure_behaviour="warn",
                version=1,
            ),
            CheckDefinition(
                id=check_id_pass,
                org_id=org_id,
                pipeline_id=pipeline_id,
                node_id=node_id,
                name="pass-check",
                check_type=CheckType.REGEX,
                config={"pattern": ".", "field": "content"},
                failure_behaviour="warn",
                version=1,
            ),
        ]

        session_factory = async_sessionmaker(db_engine, expire_on_commit=False, autobegin=False)

        results = await run_checks_persist_before_decide(
            check_defs=check_defs,
            resolve_check_target=lambda _ed: {"content": "some output"},
            resolve_model_judge=lambda _ed: None,
            run_id=run_id,
            org_id=org_id,
            session_factory=session_factory,
            node_id=node_id,
        )

        # Both checks ran
        assert results["warn-fail"].passed is False
        assert results["pass-check"].passed is True

        # Both CheckResult rows persisted to the real DB
        async with db_engine.connect() as conn:
            result = await conn.execute(
                text("SELECT check_id, passed FROM check_results WHERE run_id = :rid ORDER BY check_id"),
                {"rid": str(run_id)},
            )
            rows = result.fetchall()

        assert len(rows) == 2, f"Both check results must be persisted, got {len(rows)}"
        persisted_ids = {uuid.UUID(str(r[0])): r[1] for r in rows}
        assert persisted_ids[check_id_warn] is False, "warn check must be persisted as failed"
        assert persisted_ids[check_id_pass] is True, "pass check must be persisted as passed"

    @pytest.mark.asyncio
    async def test_mixed_block_then_warn_persists_both_before_block_raises(self, db_engine: AsyncEngine) -> None:
        """Criterion 12+13 combined: a passing warn check followed by a
        failing block check.  The warn result IS persisted; the block
        result IS persisted; then CheckBlockedError is raised."""
        org_id, acc_id = await _setup_org(db_engine)
        pipeline_id = await _insert_pipeline(db_engine, org_id, acc_id)
        snapshot_id = await _insert_snapshot(db_engine, org_id, pipeline_id)
        run_id = await _insert_run(db_engine, org_id, pipeline_id, snapshot_id)
        node_id = str(uuid.uuid4())

        check_id_warn = await _insert_check(
            db_engine,
            org_id,
            acc_id,
            pipeline_id,
            uuid.UUID(node_id),
            name="warn-pass",
        )
        check_id_block = await _insert_check(
            db_engine,
            org_id,
            acc_id,
            pipeline_id,
            uuid.UUID(node_id),
            name="block-fail",
        )

        check_defs = [
            CheckDefinition(
                id=check_id_warn,
                org_id=org_id,
                pipeline_id=pipeline_id,
                node_id=node_id,
                name="warn-pass",
                check_type=CheckType.REGEX,
                config={"pattern": ".", "field": "content"},
                failure_behaviour="warn",
                version=1,
            ),
            CheckDefinition(
                id=check_id_block,
                org_id=org_id,
                pipeline_id=pipeline_id,
                node_id=node_id,
                name="block-fail",
                check_type=CheckType.REGEX,
                config={"pattern": "^NEVER_MATCH$", "field": "content"},
                failure_behaviour="block",
                version=1,
            ),
        ]

        session_factory = async_sessionmaker(db_engine, expire_on_commit=False, autobegin=False)

        with pytest.raises(CheckBlockedError) as exc_info:
            await run_checks_persist_before_decide(
                check_defs=check_defs,
                resolve_check_target=lambda _ed: {"content": "some output"},
                resolve_model_judge=lambda _ed: None,
                run_id=run_id,
                org_id=org_id,
                session_factory=session_factory,
                node_id=node_id,
            )

        assert exc_info.value.check_name == "block-fail"

        # Both check results must be persisted
        async with db_engine.connect() as conn:
            result = await conn.execute(
                text("SELECT check_id, passed FROM check_results WHERE run_id = :rid ORDER BY check_id"),
                {"rid": str(run_id)},
            )
            rows = result.fetchall()

        assert len(rows) == 2, f"Both check results must be persisted, got {len(rows)}"
        persisted_ids = {uuid.UUID(str(r[0])): r[1] for r in rows}
        assert persisted_ids[check_id_warn] is True, "warn check must be persisted as passed"
        assert persisted_ids[check_id_block] is False, "block check must be persisted as failed"
