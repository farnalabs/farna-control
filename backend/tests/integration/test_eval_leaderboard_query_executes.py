"""Execution-level proof of the eval leaderboard query for EVERY axis (FAR-2800).

The ``group_by=agent`` join order is load-bearing: the agent axis joins
``model_backends`` on ``sr.model_backend_id``, so ``suite_runs sr`` must be
introduced before the axis joins. With the order reversed Postgres raised
``ProgrammingError: missing FROM-clause entry for table "sr"`` and the endpoint
answered 501 on every ``group_by=agent`` call. A string-order unit test cannot
catch that: this runs the built statement against the migrated Postgres for
every axis.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from farna.core.eval_engine.suite_run import (
    EVAL_LEADERBOARD_AXES,
    build_eval_leaderboard_query,
)
from tests.integration.conftest import EvalFixture, insert_eval

pytestmark = pytest.mark.integration


async def _seed_leaderboard_fixture(
    engine: AsyncEngine,
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID]:
    """Seed one org whose results cover the pipeline, node and agent axes.

    Two results share one completed suite run (so the agent axis has a
    ``model_backend_id``): one on a pipeline-only eval (pipeline axis) and one on
    a node eval (node + agent axes). Returns
    ``(org_id, pipeline_id, node_id, model_backend_id)``.
    """
    org_id = uuid.uuid4()
    account_id = uuid.uuid4()
    pipeline_id = uuid.uuid4()
    model_backend_id = uuid.uuid4()
    suite_id = uuid.uuid4()
    dataset_id = uuid.uuid4()
    suite_run_id = uuid.uuid4()
    node_id = uuid.uuid4()
    slug = f"leaderboard-{org_id.hex[:8]}"

    async with engine.begin() as conn:
        await conn.execute(
            text("INSERT INTO organisations (id, name, slug, settings_json) VALUES (:id, :n, :s, '{}'::json)"),
            {"id": str(org_id), "n": slug, "s": slug},
        )
        await conn.execute(
            text("INSERT INTO accounts (id, email, display_name, password_hash, auth_provider, active) VALUES (:id, :e, :n, 'hash', 'local', true)"),
            {"id": str(account_id), "e": f"{slug}@test.com", "n": slug},
        )
        await conn.execute(
            text("INSERT INTO pipelines (id, organisation_id, name, account_id, max_concurrent_runs, lock_wait_timeout_seconds, node_timeout_seconds, run_context_defaults, graph_nodes_json) VALUES (:id, :oid, :n, :aid, 10, 30, 300, '{}'::json, '[]'::json)"),
            {"id": str(pipeline_id), "oid": str(org_id), "n": slug, "aid": str(account_id)},
        )
        await conn.execute(
            text(
                "INSERT INTO model_backends (id, organisation_id, name, display_name, provider, model_id, "
                "default_params, visibility, credentials_ciphertext, status, account_id) "
                "VALUES (:id, :oid, 'Test Backend', 'Test Backend', 'opencode', 'test-model', '{}'::jsonb, "
                "'org', ''::bytea, 'active', :aid)"
            ),
            {"id": str(model_backend_id), "oid": str(org_id), "aid": str(account_id)},
        )
        await conn.execute(
            text("INSERT INTO eval_suites (id, organisation_id, name, visibility, owner_team_id) VALUES (:id, :oid, 'Test Suite', 'org', NULL)"),
            {"id": str(suite_id), "oid": str(org_id)},
        )
        await conn.execute(
            text("INSERT INTO eval_datasets (id, organisation_id, name, visibility, owner_team_id, version) VALUES (:id, :oid, 'Test Dataset', 'org', NULL, 1)"),
            {"id": str(dataset_id), "oid": str(org_id)},
        )
        await conn.execute(
            text(
                "INSERT INTO suite_runs (id, organisation_id, suite_id, dataset_id, dataset_version, "
                "definition_checksum, model_backend_id, state, total_cases, passed_cases, failed_cases, "
                "excluded_case_count, created_at, completed_at) VALUES (:id, :oid, :sid, :did, 1, 'checksum', "
                ":mbid, 'completed', 2, 1, 1, 0, now(), now())"
            ),
            {
                "id": str(suite_run_id),
                "oid": str(org_id),
                "sid": str(suite_id),
                "did": str(dataset_id),
                "mbid": str(model_backend_id),
            },
        )

    pipeline_eval = uuid.uuid4()
    node_eval = uuid.uuid4()
    async with engine.begin() as conn:
        await insert_eval(
            conn,
            EvalFixture(
                id=pipeline_eval,
                organisation_id=org_id,
                pipeline_id=pipeline_id,
                name=f"{slug}-pipeline",
                eval_type="regex",
                account_id=account_id,
            ),
        )
        await insert_eval(
            conn,
            EvalFixture(
                id=node_eval,
                organisation_id=org_id,
                pipeline_id=pipeline_id,
                name=f"{slug}-node",
                eval_type="regex",
                account_id=account_id,
                node_id=node_id,
            ),
        )
        for eval_id, passed, outcome in ((pipeline_eval, True, "pass"), (node_eval, False, "fail")):
            await conn.execute(
                text("INSERT INTO eval_results (id, organisation_id, suite_run_id, eval_id, passed, outcome, evaluated_at) VALUES (:id, :oid, :srid, :eid, :passed, :outcome, now())"),
                {
                    "id": str(uuid.uuid4()),
                    "oid": str(org_id),
                    "srid": str(suite_run_id),
                    "eid": str(eval_id),
                    "passed": passed,
                    "outcome": outcome,
                },
            )

    return org_id, pipeline_id, node_id, model_backend_id


@pytest.mark.parametrize("group_by", EVAL_LEADERBOARD_AXES)
@pytest.mark.asyncio
async def test_every_leaderboard_axis_executes_against_postgres(
    db_engine: AsyncEngine,
    group_by: str,
) -> None:
    org_id, pipeline_id, node_id, model_backend_id = await _seed_leaderboard_fixture(db_engine)

    statement, params = build_eval_leaderboard_query(org_id=org_id, group_by=group_by, days=1)

    async with db_engine.connect() as conn:
        rows = (await conn.execute(text(statement), params)).all()

    # The point of the test: the statement EXECUTES (no "missing FROM-clause
    # entry for table sr" on the agent axis) and groups to the expected axis key.
    expected_key = {"pipeline": pipeline_id, "node": node_id, "agent": model_backend_id}[group_by]
    assert {row.axis_key for row in rows} == {expected_key}
