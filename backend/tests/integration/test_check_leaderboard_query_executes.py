"""Execution-level proof of the check leaderboard query for EVERY axis (FAR-2800).

The ``group_by=agent`` join order is load-bearing: the agent axis joins
``model_backends`` on ``sr.model_backend_id``, so ``check_suite_runs sr`` must be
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

from farna.core.check_engine.suite_run import (
    CHECK_LEADERBOARD_AXES,
    build_check_leaderboard_query,
)
from tests.integration.conftest import CheckFixture, insert_check

pytestmark = pytest.mark.integration


async def _seed_leaderboard_fixture(
    engine: AsyncEngine,
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID]:
    """Seed one org whose results cover the pipeline, node and agent axes.

    Two results share one completed suite run (so the agent axis has a
    ``model_backend_id``): one on a pipeline-only check (pipeline axis) and one on
    a node check (node + agent axes). Returns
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
            text(
                "INSERT INTO pipelines (id, organisation_id, name, account_id, max_concurrent_runs, lock_wait_timeout_seconds, node_timeout_seconds, run_context_defaults, graph_nodes_json, workspace_id) VALUES (:id, :oid, :n, :aid, 10, 30, 300, '{}'::json, '[]'::json, test_default_workspace(:oid))"
            ),
            {"id": str(pipeline_id), "oid": str(org_id), "n": slug, "aid": str(account_id)},
        )
        await conn.execute(
            text(
                "INSERT INTO model_backends (id, organisation_id, name, display_name, provider, model_id, default_params, visibility, credentials_ciphertext, status, account_id, workspace_id) VALUES (:id, :oid, 'Test Backend', 'Test Backend', 'opencode', 'test-model', '{}'::jsonb, 'org', ''::bytea, 'active', :aid, test_default_workspace(:oid))"  # noqa: E501
            ),
            {"id": str(model_backend_id), "oid": str(org_id), "aid": str(account_id)},
        )
        await conn.execute(
            text("INSERT INTO check_suites (id, organisation_id, name, visibility, owner_team_id, workspace_id) VALUES (:id, :oid, 'Test Suite', 'org', NULL, test_default_workspace(:oid))"),
            {"id": str(suite_id), "oid": str(org_id)},
        )
        await conn.execute(
            text("INSERT INTO check_datasets (id, organisation_id, name, visibility, owner_team_id, version, workspace_id) VALUES (:id, :oid, 'Test Dataset', 'org', NULL, 1, test_default_workspace(:oid))"),
            {"id": str(dataset_id), "oid": str(org_id)},
        )
        await conn.execute(
            text(
                "INSERT INTO check_suite_runs (id, organisation_id, suite_id, dataset_id, dataset_version, "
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

    pipeline_check = uuid.uuid4()
    node_check = uuid.uuid4()
    async with engine.begin() as conn:
        await insert_check(
            conn,
            CheckFixture(
                id=pipeline_check,
                organisation_id=org_id,
                pipeline_id=pipeline_id,
                name=f"{slug}-pipeline",
                check_type="regex",
                account_id=account_id,
            ),
        )
        await insert_check(
            conn,
            CheckFixture(
                id=node_check,
                organisation_id=org_id,
                pipeline_id=pipeline_id,
                name=f"{slug}-node",
                check_type="regex",
                account_id=account_id,
                node_id=node_id,
            ),
        )
        for check_id, passed, outcome in ((pipeline_check, True, "pass"), (node_check, False, "fail")):
            await conn.execute(
                text("INSERT INTO check_results (id, organisation_id, suite_run_id, check_id, passed, outcome, evaluated_at) VALUES (:id, :oid, :srid, :eid, :passed, :outcome, now())"),
                {
                    "id": str(uuid.uuid4()),
                    "oid": str(org_id),
                    "srid": str(suite_run_id),
                    "eid": str(check_id),
                    "passed": passed,
                    "outcome": outcome,
                },
            )

    return org_id, pipeline_id, node_id, model_backend_id


@pytest.mark.parametrize("group_by", CHECK_LEADERBOARD_AXES)
@pytest.mark.asyncio
async def test_every_leaderboard_axis_executes_against_postgres(
    db_engine: AsyncEngine,
    group_by: str,
) -> None:
    org_id, pipeline_id, node_id, model_backend_id = await _seed_leaderboard_fixture(db_engine)

    statement, params = build_check_leaderboard_query(org_id=org_id, group_by=group_by, days=1)

    async with db_engine.connect() as conn:
        rows = (await conn.execute(text(statement), params)).all()

    # The point of the test: the statement EXECUTES (no "missing FROM-clause
    # entry for table sr" on the agent axis) and groups to the expected axis key.
    expected_key = {"pipeline": pipeline_id, "node": node_id, "agent": model_backend_id}[group_by]
    assert {row.axis_key for row in rows} == {expected_key}
