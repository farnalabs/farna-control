"""ADR 070 §3 — the export/migration lanes must see the org's TEAM-OWNED rows.

Three lanes read the org's data with a session they acquire themselves, and all
three re-applied (or mapped) only ``app.organisation_id``:

* ``cli/migrate.py`` — ``export-org`` / ``import-org`` (pipelines, runs, agents,
  connector instances, library primitives, model backends);
* ``cli/migrate_org.py`` — the legacy ``export-org`` / ``import-org`` (the same
  team-scoped tables, and it opened the process factory with NO org scope at
  all);
* ``db/crud/org_deletion.py`` — the admin export opens a separate READ ONLY
  REPEATABLE READ snapshot connection and re-applied the org only.

Once ADR 070 Phase 1B puts the team predicate on the runs family, an org-only
read of a team-owned row returns ZERO rows. For a MIGRATION that is a silent
partial export; for the deletion archive it is worse, because the bundle is the
org's only copy of that data and the module's contract is that a table missing
from it is data the org never gets back.

Each test below seeds ONE team-private pipeline and proves both directions:
the org-only read omits it (the negative control) and the lane, through its
background grant, includes it.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import click
import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from farna.cli import migrate, migrate_org
from farna.db.crud import org_deletion
from farna.db.models.pipeline import Pipeline
from farna.db.rls import set_rls_org

pytestmark = pytest.mark.integration


async def _seed_team(db_engine: AsyncEngine, org_id: uuid.UUID, owner_id: uuid.UUID, label: str) -> uuid.UUID:
    """A committed team in ``org_id`` (RLS is bypassed on the migrator engine)."""
    from farna.db.crud.team import create_team

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as session, session.begin():
        await session.execute(text("SELECT set_config('app.organisation_id', :oid, true)"), {"oid": str(org_id)})
        team = await create_team(
            session,
            org_id=org_id,
            name=f"export-grant-{label}-{uuid.uuid4().hex[:6]}",
            account_id=owner_id,
        )
        return team.id


async def _insert_team_private_pipeline(
    db_engine: AsyncEngine,
    org_id: uuid.UUID,
    account_id: uuid.UUID,
    team_id: uuid.UUID,
) -> uuid.UUID:
    """A committed TEAM-PRIVATE pipeline owned by ``team_id`` (RLS-hidden elsewhere)."""
    pipeline_id = uuid.uuid4()
    async with db_engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO pipelines (id, organisation_id, name, account_id, max_concurrent_runs, lock_wait_timeout_seconds, "
                "node_timeout_seconds, run_context_defaults, graph_nodes_json, default_autonomy_level, visibility, owner_team_i"
                "d, workspace_id) VALUES (:id, :oid, :name, :aid, 10, 30, 300, '{}'::json, '[]'::json, 'manual_approval', 'team"
                "', :tid, test_default_workspace(:oid))"
            ),
            {
                "id": str(pipeline_id),
                "oid": str(org_id),
                "aid": str(account_id),
                "tid": str(team_id),
                "name": f"export-grant-{pipeline_id.hex[:8]}",
            },
        )
    return pipeline_id


async def _pipeline_row_exists(db_engine: AsyncEngine, pipeline_id: uuid.UUID) -> bool:
    """Superuser read — the team-private pipeline demonstrably exists, RLS aside."""
    async with db_engine.connect() as conn:
        row = (await conn.execute(text("SELECT id FROM pipelines WHERE id = :id"), {"id": str(pipeline_id)})).scalar_one_or_none()
    return row is not None


def _pipeline_ids(rows: list[dict[str, object]]) -> set[str]:
    return {str(row["id"]) for row in rows}


async def _org_only_session(app_engine: AsyncEngine, org_id: uuid.UUID) -> object:
    """An org-only session, entered by the caller (the PRE-CONVERSION shape)."""
    factory = async_sessionmaker(app_engine, expire_on_commit=False, autobegin=False)
    session = factory()
    await session.__aenter__()
    await session.begin()
    await set_rls_org(session, org_id)
    return session


async def _close_org_only_session(session: object) -> None:
    await session.__aexit__(None, None, None)  # type: ignore[attr-defined]


async def _cleanup(db_engine: AsyncEngine, *, pipeline_id: uuid.UUID, team_id: uuid.UUID) -> None:
    async with db_engine.begin() as conn:
        await conn.execute(text("DELETE FROM pipelines WHERE id = :id"), {"id": str(pipeline_id)})
        await conn.execute(text("DELETE FROM team_memberships WHERE team_id = :id"), {"id": str(team_id)})
        await conn.execute(text("DELETE FROM teams WHERE id = :id"), {"id": str(team_id)})


# ── cli/migrate.py: export-org ────────────────────────────────────────────────


async def test_the_click_migration_export_includes_team_owned_rows_through_the_grant(
    db_engine: AsyncEngine,
    app_engine: AsyncEngine,
    test_org: uuid.UUID,
    test_user: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The real ``export-org`` lane (``_async_export_org``) files the team-owned row.

    Drives the click entrypoint itself rather than calling the export body with a
    hand-built session, so the session acquisition inside ``_async_export_org``
    is the code under test: revert it to the org-only factory and the team-owned
    pipeline disappears from the written bundle.
    """
    team_id = await _seed_team(db_engine, test_org, test_user, "click")
    pipeline_id = await _insert_team_private_pipeline(db_engine, test_org, test_user, team_id)

    try:
        assert await _pipeline_row_exists(db_engine, pipeline_id) is True

        # NEGATIVE CONTROL — the org-only read (what the lane mapped before)
        # silently omits the team-owned pipeline.
        org_only = await _org_only_session(app_engine, test_org)
        try:
            org_only_bundle = await migrate._collect_org_data(org_only, test_org, pipelines_only=True)
        finally:
            await _close_org_only_session(org_only)
        assert str(pipeline_id) not in _pipeline_ids(org_only_bundle["pipelines"])

        # THE LANE — drive the real ``export-org`` entrypoint over the RLS
        # engine. It must acquire its session from ``background_session``; an
        # org-only acquisition drops the team-owned pipeline from the file.
        monkeypatch.setattr(
            migrate,
            "AsyncSessionLocal",
            async_sessionmaker(app_engine, expire_on_commit=False, autobegin=False),
        )
        ctx = click.Context(migrate.export_org)
        ctx.obj = {"admin_user_id": "__admin_secret__"}
        output = tmp_path / "export.jsonl"
        await migrate._async_export_org(ctx, test_org, output, migrate._ScopeFlags(pipelines_only=True))

        _meta, records = migrate._read_jsonl_sync(output)
        exported_pipeline_ids = {str(rec["id"]) for rec in records if rec.get("__table__") == "pipelines"}
        assert str(pipeline_id) in exported_pipeline_ids
    finally:
        await _cleanup(db_engine, pipeline_id=pipeline_id, team_id=team_id)


# ── cli/migrate_org.py: legacy export-org ─────────────────────────────────────


async def test_the_legacy_migration_export_includes_team_owned_rows_through_the_grant(
    db_engine: AsyncEngine,
    app_engine: AsyncEngine,
    test_org: uuid.UUID,
    test_user: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``_do_export`` end to end, with its factory pointed at the RLS engine."""
    team_id = await _seed_team(db_engine, test_org, test_user, "legacy")
    pipeline_id = await _insert_team_private_pipeline(db_engine, test_org, test_user, team_id)

    try:
        assert await _pipeline_row_exists(db_engine, pipeline_id) is True

        # NEGATIVE CONTROL — the export body's own read with org context alone.
        org_only = await _org_only_session(app_engine, test_org)
        try:
            omitted = await migrate_org._export_entity(org_only, Pipeline, test_org)
        finally:
            await _close_org_only_session(org_only)
        assert str(pipeline_id) not in _pipeline_ids(omitted)

        # THE LANE — ``_do_export`` now acquires its session from
        # background_session, over the factory this module already exposes.
        monkeypatch.setattr(
            migrate_org,
            "AsyncSessionLocal",
            async_sessionmaker(app_engine, expire_on_commit=False, autobegin=False),
        )
        bundle = await migrate_org._do_export(test_org, Path("unused-for-this-test.json"))
        assert str(pipeline_id) in _pipeline_ids(bundle["pipelines"])
    finally:
        await _cleanup(db_engine, pipeline_id=pipeline_id, team_id=team_id)


# ── db/crud/org_deletion.py: the admin export snapshot ────────────────────────


@asynccontextmanager
async def _rls_login_engine(db_engine: AsyncEngine, migrated_db_url: str) -> AsyncIterator[AsyncEngine]:
    """An engine that runs under RLS through its URL USER, not ``SET ROLE``.

    The shared ``app_engine`` fixture applies RLS by running ``SET ROLE`` on
    every pool checkout. That is invisible to the snapshot path: SQLAlchemy
    applies ``execution_options(isolation_level=...)`` by rolling the DBAPI
    connection back, and PostgreSQL reverts a transactional ``SET ROLE`` on
    ROLLBACK — so a ``SET ROLE``-based engine silently runs the snapshot as the
    container SUPERUSER, where RLS never applies and the test would prove
    nothing. A dedicated LOGIN role (non-superuser, NOBYPASSRLS) as the
    connection's own user survives isolation changes, so the arm below really
    exercises the policy.

    Production is unaffected: ``farna_control_app`` IS the engine URL user, so
    the snapshot connection runs as the app role there.
    """
    role = "farna_export_grant_login"
    password = "export-grant-pw"
    async with db_engine.begin() as conn:
        await conn.execute(text(f'DROP ROLE IF EXISTS "{role}"'))
        await conn.execute(text(f"CREATE ROLE \"{role}\" NOSUPERUSER NOBYPASSRLS LOGIN PASSWORD '{password}'"))
        await conn.execute(text(f'GRANT USAGE ON SCHEMA public TO "{role}"'))
        await conn.execute(text(f'GRANT ALL ON ALL TABLES IN SCHEMA public TO "{role}"'))
        await conn.execute(text(f'GRANT ALL ON ALL SEQUENCES IN SCHEMA public TO "{role}"'))

    url = make_url(migrated_db_url).set(username=role, password=password)
    engine = create_async_engine(url, echo=False, poolclass=NullPool)
    try:
        yield engine
    finally:
        await engine.dispose()
        async with db_engine.begin() as conn:
            await conn.execute(text(f'DROP OWNED BY "{role}"'))
            await conn.execute(text(f'DROP ROLE IF EXISTS "{role}"'))


async def _org_only_export_bundle(app_engine: AsyncEngine, org_id: uuid.UUID) -> dict[str, object]:
    """The PRE-CONVERSION snapshot: READ ONLY / REPEATABLE READ, org context only.

    Byte-for-byte the body ``_collect_org_export_in_snapshot`` used to run, so
    the negative control exercises the exact connection shape whose grant was
    incomplete.
    """
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import AsyncSession

    from farna.db.models.organisation import Organisation
    from farna.db.soft_delete import include_soft_deleted

    async with app_engine.connect() as base_conn:
        conn = await base_conn.execution_options(isolation_level="REPEATABLE READ")
        await conn.execute(text("SET TRANSACTION READ ONLY"))
        factory = async_sessionmaker(bind=conn, class_=AsyncSession, expire_on_commit=False, autocommit=False, autoflush=False)
        async with factory() as session, session.begin():
            await set_rls_org(session, org_id)
            org = (await session.execute(include_soft_deleted(select(Organisation).where(Organisation.id == org_id)))).scalar_one()
            return await org_deletion._collect_org_export(session, org)


async def test_the_org_export_snapshot_includes_team_owned_rows_through_the_grant(
    db_engine: AsyncEngine,
    migrated_db_url: str,
    test_org: uuid.UUID,
    test_user: uuid.UUID,
) -> None:
    """The deletion archive must carry the org's team-owned rows, not just its own."""
    team_id = await _seed_team(db_engine, test_org, test_user, "archive")
    pipeline_id = await _insert_team_private_pipeline(db_engine, test_org, test_user, team_id)

    try:
        assert await _pipeline_row_exists(db_engine, pipeline_id) is True

        async with _rls_login_engine(db_engine, migrated_db_url) as rls_engine:
            # NEGATIVE CONTROL — the org-only snapshot omits the team-owned
            # pipeline, so the "full" export would be silently partial after
            # Phase 1B. Same READ ONLY / REPEATABLE READ shape, same body.
            omitted = await _org_only_export_bundle(rls_engine, test_org)
            assert str(pipeline_id) not in _pipeline_ids(omitted["pipelines"])

            # THE LANE — the snapshot re-applies the WHOLE grant now, so the
            # archive carries the team-owned pipeline too.
            bundle = await org_deletion._collect_org_export_in_snapshot(test_org, engine=rls_engine)
            assert str(pipeline_id) in _pipeline_ids(bundle["pipelines"])
    finally:
        await _cleanup(db_engine, pipeline_id=pipeline_id, team_id=team_id)
