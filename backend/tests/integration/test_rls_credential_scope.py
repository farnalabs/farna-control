"""ADR 070 §5 / Phase 1B readiness — credential-scope GUC + team-blind org reads.

Real Postgres, migrated schema, RLS enforced through the non-superuser role.
Proves:

1. ``app.credential_scope`` is text, nullable, transaction-local: it dies at
   COMMIT, is cleared by the pool-checkout reset (so it is in
   ``_RLS_CONFIG_NAMES``), and the interactive bootstrap clear path never sets
   it.
2. The GUC is written only by the server-side principal binding
   (``apply_principal_credential_scope``) for an org-scoped API key with no
   team, and stays unset for every other credential.
3. The compliance evidence index and the audit-event list run TEAM-BLIND under
   a team-shaped caller context (``app.execution_context = 'true'`` during the
   read, restored afterwards), so neither org-wide read can be narrowed by a
   team GUC.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import event, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from farna.auth.dependencies import apply_principal_credential_scope
from farna.auth.jwt import TenantPrincipal
from farna.core.audit_logger import list_audit_events
from farna.db.crud.team_scope import team_blind_org_scope
from farna.db.rls import (
    CREDENTIAL_SCOPE_GUC,
    CREDENTIAL_SCOPE_ORG,
    clear_rls_bootstrap_context,
    register_rls_reset_hook,
    set_rls_bootstrap_context,
    set_rls_credential_scope,
    set_rls_org,
    set_rls_user_context,
)

pytestmark = pytest.mark.integration

_ORGANISATION_INSERT = "INSERT INTO organisations (id, name, slug, settings_json) VALUES (:id, :name, :slug, '{}'::json)"
_ACCOUNT_INSERT = "INSERT INTO accounts (id, email, display_name, auth_provider, active, password_hash) VALUES (:id, :email, :name, 'local', true, 'hash')"
_TEAM_INSERT = "INSERT INTO teams (id, organisation_id, name, account_id, notification_endpoints, settings) VALUES (:id, :oid, :name, :aid, '[]'::jsonb, '{}'::jsonb)"
_PIPELINE_INSERT = "INSERT INTO pipelines (id, organisation_id, name, account_id, visibility, owner_team_id) VALUES (:id, :oid, :name, :aid, 'team', :tid)"
_SNAPSHOT_INSERT = (
    "INSERT INTO pipeline_snapshots (id, pipeline_id, organisation_id, "
    "snapshot_version, graph_json, connector_bindings_json, schema_pins_json, "
    "prompt_pins_json, model_backend_pins_json, run_context_defaults, config_json) "
    "VALUES (:id, :pid, :oid, 1, '{}'::json, '[]'::json, '[]'::json, '[]'::json, '[]'::json, '{}'::json, '{}'::json)"
)
_RUN_INSERT = "INSERT INTO runs (id, organisation_id, pipeline_id, snapshot_id, trigger_type, status, run_number, input_hash, langgraph_thread_id, owner_team_id) VALUES (:id, :oid, :pid, :sid, 'manual', 'complete', 1, :hash, :thread, :tid)"
_AUDIT_EVENT_INSERT = "INSERT INTO audit_events (id, organisation_id, event_type, account_id, payload_json) VALUES (:id, :oid, :event_type, :aid, '{}'::jsonb)"


@pytest_asyncio.fixture
async def seeded_org(db_engine: AsyncEngine) -> AsyncIterator[dict[str, uuid.UUID]]:
    """One org with a team-owned pipeline/snapshot/run and two audit events."""
    seeded = {name: uuid.uuid4() for name in ("org", "account", "team", "pipeline", "snapshot", "run", "audit_a", "audit_b")}
    slug = f"cred-scope-{seeded['org'].hex[:10]}"
    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(
            text(_ORGANISATION_INSERT),
            {"id": str(seeded["org"]), "name": f"Credential Scope Org {slug}", "slug": slug},
        )
        await conn.execute(
            text(_ACCOUNT_INSERT),
            {"id": str(seeded["account"]), "email": f"{slug}@example.com", "name": slug},
        )
        await conn.execute(
            text(_TEAM_INSERT),
            {"id": str(seeded["team"]), "oid": str(seeded["org"]), "name": f"{slug}-team", "aid": str(seeded["account"])},
        )
        await conn.execute(
            text(_PIPELINE_INSERT),
            {
                "id": str(seeded["pipeline"]),
                "oid": str(seeded["org"]),
                "name": f"{slug}-pipeline",
                "aid": str(seeded["account"]),
                "tid": str(seeded["team"]),
            },
        )
        await conn.execute(
            text(_SNAPSHOT_INSERT),
            {"id": str(seeded["snapshot"]), "pid": str(seeded["pipeline"]), "oid": str(seeded["org"])},
        )
        await conn.execute(
            text(_RUN_INSERT),
            {
                "id": str(seeded["run"]),
                "oid": str(seeded["org"]),
                "pid": str(seeded["pipeline"]),
                "sid": str(seeded["snapshot"]),
                "hash": "e" * 64,
                "thread": f"{slug}-run",
                "tid": str(seeded["team"]),
            },
        )
        for key in ("audit_a", "audit_b"):
            await conn.execute(
                text(_AUDIT_EVENT_INSERT),
                {
                    "id": str(seeded[key]),
                    "oid": str(seeded["org"]),
                    "event_type": f"test.{key}",
                    "aid": str(seeded["account"]),
                },
            )
    try:
        yield seeded
    finally:
        # audit_events is append-only (DELETE/UPDATE are rejected by a DB
        # trigger), so the seeded org, account and audit rows stay in the
        # per-session test container; only the mutable children are removed.
        async with db_engine.connect() as conn, conn.begin():
            await conn.execute(text("DELETE FROM runs WHERE organisation_id = :oid"), {"oid": str(seeded["org"])})
            await conn.execute(text("DELETE FROM pipeline_snapshots WHERE organisation_id = :oid"), {"oid": str(seeded["org"])})
            await conn.execute(text("DELETE FROM pipelines WHERE organisation_id = :oid"), {"oid": str(seeded["org"])})
            await conn.execute(text("DELETE FROM teams WHERE organisation_id = :oid"), {"oid": str(seeded["org"])})


async def _current_setting(session: AsyncSession | Any, name: str) -> str | None:
    return (await session.execute(text("SELECT current_setting(:name, true)"), {"name": name})).scalar()


# ---------------------------------------------------------------------------
# 1. The GUC: nullable, transaction-local, reset on checkout, untouched by
#    the interactive-bootstrap clear path.
# ---------------------------------------------------------------------------


async def test_credential_scope_is_transaction_local(db_engine: AsyncEngine) -> None:
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as session:
        async with session.begin():
            await set_rls_credential_scope(session, CREDENTIAL_SCOPE_ORG)
            inside = await _current_setting(session, CREDENTIAL_SCOPE_GUC)
        assert inside == CREDENTIAL_SCOPE_ORG

        # Set LOCAL dies at COMMIT.
        async with session.begin():
            after = await _current_setting(session, CREDENTIAL_SCOPE_GUC)
        assert after in (None, ""), f"credential scope survived COMMIT as {after!r}"


async def test_credential_scope_is_cleared_on_a_pool_checkout(migrated_db_url: str) -> None:
    """Proves ``app.credential_scope`` is in ``_RLS_CONFIG_NAMES``."""
    engine = create_async_engine(migrated_db_url, pool_size=1, max_overflow=0)
    try:
        register_rls_reset_hook(engine)

        async with engine.connect() as conn:  # checkout 1 — the only pooled connection
            await conn.execute(text(f"SELECT set_config('{CREDENTIAL_SCOPE_GUC}', 'org', false)"))
            await conn.commit()
            left_behind = (await conn.execute(text(f"SELECT current_setting('{CREDENTIAL_SCOPE_GUC}', true)"))).scalar()
            await conn.commit()
        assert left_behind == CREDENTIAL_SCOPE_ORG, "setup failed: the session-level value was not visible on its own connection"

        async with engine.connect() as conn:  # checkout 2 — same physical connection
            cleared = (await conn.execute(text(f"SELECT current_setting('{CREDENTIAL_SCOPE_GUC}', true)"))).scalar()
            await conn.commit()
        assert cleared != CREDENTIAL_SCOPE_ORG, f"credential scope survived a pool checkout as {cleared!r}"
    finally:
        await engine.dispose()


async def test_bootstrap_clear_never_sets_credential_scope(db_engine: AsyncEngine) -> None:
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as session, session.begin():
        await set_rls_bootstrap_context(session)
        await clear_rls_bootstrap_context(session)
        scope = await _current_setting(session, CREDENTIAL_SCOPE_GUC)
        bootstrap = await _current_setting(session, "app.bootstrap_context")
    assert bootstrap == "false"
    assert scope in (None, ""), f"bootstrap clear path wrote credential scope {scope!r}"


async def test_setter_writes_only_the_closed_vocabulary(db_engine: AsyncEngine) -> None:
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as session, session.begin():
        with pytest.raises(ValueError, match="Unknown credential scope"):
            await set_rls_credential_scope(session, "org:from-a-client")
        assert await _current_setting(session, CREDENTIAL_SCOPE_GUC) in (None, "")


# ---------------------------------------------------------------------------
# 2. The binding sets only for the org-scoped, team-less API key.
# ---------------------------------------------------------------------------


async def test_principal_binding_sets_the_guc_only_for_an_org_scoped_teamless_key(
    db_engine: AsyncEngine,
    seeded_org: dict[str, uuid.UUID],
) -> None:
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    org_id = seeded_org["org"]
    account_id = seeded_org["account"]
    team_id = seeded_org["team"]

    api_key = TenantPrincipal(
        username="ci-key",
        organisation_id=org_id,
        account_id=account_id,
        org_role="runner",
        via_api_key=True,
        key_scope="org",
        team_id=None,
    )
    async with factory() as session, session.begin():
        await set_rls_org(session, org_id)
        await apply_principal_credential_scope(session, api_key)
        assert await _current_setting(session, CREDENTIAL_SCOPE_GUC) == CREDENTIAL_SCOPE_ORG

    for other in (
        TenantPrincipal(
            username="team-key",
            organisation_id=org_id,
            account_id=account_id,
            org_role="runner",
            via_api_key=True,
            key_scope="org",
            team_id=team_id,
        ),
        TenantPrincipal(
            username="user-key",
            organisation_id=org_id,
            account_id=account_id,
            org_role="operator",
            via_api_key=True,
            key_scope="user",
            team_id=None,
        ),
        TenantPrincipal(
            username="jwt-user",
            organisation_id=org_id,
            account_id=account_id,
            org_role="operator",
        ),
    ):
        async with factory() as session, session.begin():
            await set_rls_org(session, org_id)
            await apply_principal_credential_scope(session, other)
            assert await _current_setting(session, CREDENTIAL_SCOPE_GUC) in (None, "")


# ---------------------------------------------------------------------------
# 3. Team-blind org reads.
# ---------------------------------------------------------------------------


@asynccontextmanager
async def _capture_sql(engine: AsyncEngine) -> AsyncIterator[list[str]]:
    statements: list[str] = []

    def _record(_conn: Any, _cursor: Any, statement: str, _parameters: Any, _context: Any, _executemany: bool) -> None:
        statements.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", _record)
    try:
        yield statements
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", _record)


async def test_team_blind_helper_widens_and_restores_execution_context(
    db_engine: AsyncEngine,
    seeded_org: dict[str, uuid.UUID],
) -> None:
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    org_id = seeded_org["org"]
    async with factory() as session, session.begin():
        await set_rls_org(session, org_id)
        assert await _current_setting(session, "app.execution_context") in (None, "")
        async with team_blind_org_scope(session, org_id):
            assert await _current_setting(session, "app.execution_context") == "true"
            assert await _current_setting(session, "app.organisation_id") == str(org_id)
        assert await _current_setting(session, "app.execution_context") in (None, "")


async def _abort_inside_team_blind_scope(session: AsyncSession, org_id: uuid.UUID) -> None:
    async with session.begin():
        await set_rls_org(session, org_id)
        async with team_blind_org_scope(session, org_id):
            await session.execute(text("SET LOCAL statement_timeout = '50ms'"))
            await session.execute(text("SELECT pg_sleep(0.5)"))


async def test_team_blind_scope_preserves_original_error_when_restore_fails_after_abort(
    db_engine: AsyncEngine,
    seeded_org: dict[str, uuid.UUID],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An aborted wrapped transaction keeps the original query-cancel error."""
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    org_id = seeded_org["org"]
    async with factory() as session:
        with pytest.raises(DBAPIError) as exc_info:
            await _abort_inside_team_blind_scope(session, org_id)

    assert "statement timeout" in str(exc_info.value).lower()
    assert any("team_blind_org_scope.restore_failed_after_error" in record.getMessage() for record in caplog.records)


async def test_list_audit_events_runs_team_blind_and_restores_the_caller_context(
    app_engine: AsyncEngine,
    seeded_org: dict[str, uuid.UUID],
) -> None:
    factory = async_sessionmaker(app_engine, expire_on_commit=False)
    org_id = seeded_org["org"]
    async with factory() as session, session.begin():
        await set_rls_org(session, org_id)
        # A team-shaped caller context: execution_context is NOT widened by the caller.
        await set_rls_user_context(session, seeded_org["account"], "viewer")
        async with _capture_sql(app_engine) as statements:
            result = await list_audit_events(session, org_id)
        after = await _current_setting(session, "app.execution_context")

    returned_ids = {item["id"] for item in result["items"]}
    assert {str(seeded_org["audit_a"]), str(seeded_org["audit_b"])} <= returned_ids
    assert after in (None, ""), "list_audit_events did not restore the caller's execution_context"

    widen_index = next(index for index, sql in enumerate(statements) if "set_config('app.organisation_id'" in sql and "set_config('app.execution_context'" in sql and "'true'" in sql)
    audit_select_index = next(index for index, sql in enumerate(statements) if "FROM audit_events" in sql)
    restore_index = max(index for index, sql in enumerate(statements) if "set_config('app.organisation_id'" in sql and "set_config('app.execution_context'" in sql and "'true'" not in sql)
    assert widen_index < audit_select_index < restore_index


async def test_evidence_index_reads_team_blind_under_a_team_shaped_caller(
    app_engine: AsyncEngine,
    seeded_org: dict[str, uuid.UUID],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from farna.api.routes import compliance as compliance_module
    from farna.compliance.evidence_index import build_evidence_index as real_build

    org_id = seeded_org["org"]
    principal = TenantPrincipal(
        username="operator@example.com",
        organisation_id=org_id,
        account_id=seeded_org["account"],
        org_role="operator",
    )
    observed: dict[str, object] = {}

    async def _probe(session: AsyncSession, organisation_id: uuid.UUID, **kwargs: Any) -> Any:
        observed["execution_context"] = await _current_setting(session, "app.execution_context")
        observed["organisation_id"] = await _current_setting(session, "app.organisation_id")
        return await real_build(session, organisation_id, **kwargs)

    monkeypatch.setattr(compliance_module, "build_evidence_index", _probe)

    factory = async_sessionmaker(app_engine, expire_on_commit=False)
    async with factory() as session:
        index = await compliance_module.get_evidence_index_endpoint(session=session, principal=principal)

    assert index.organisation_id == str(org_id)
    assert observed["execution_context"] == "true", "the evidence index must read team-blind"
    assert observed["organisation_id"] == str(org_id)
    run_snapshot = next(entry for entry in index.artifacts if entry.artifact_type == "run_snapshot")
    assert run_snapshot.record_count is not None
    assert run_snapshot.record_count >= 1
