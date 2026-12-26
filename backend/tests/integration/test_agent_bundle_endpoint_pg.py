"""FAR-3521 - HTTP endpoint coverage for the dedicated agent bundle-fetch grant."""

from __future__ import annotations

import logging
import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from farna.auth.api_key import create_api_key
from farna.auth.jwt import create_access_token
from farna.core.agent_bundle_grants import generate_bundle_token, hash_bundle_token
from farna.core.credential_issuer import default_credential_issuer
from farna.db.background import background_session
from tests.integration._agent_bundle_seed import (
    NODE_ID,
    attempt_key_for,
    fetch_audit_rows,
    insert_raw_grant,
    seed_account,
    seed_agent,
    seed_bundle_version,
    seed_org,
    seed_pipeline_snapshot_run,
)

pytestmark = pytest.mark.integration

_VALID_32 = "a" * 32


def _factory(engine: AsyncEngine) -> async_sessionmaker:
    return async_sessionmaker(engine, expire_on_commit=False)


@pytest_asyncio.fixture
async def bundle_client(db_url: str, app_engine: AsyncEngine) -> AsyncGenerator[AsyncClient, None]:
    from farna.api.dependencies import _get_engine, get_db_session, get_plan_context, get_shared_session_factory
    from farna.api.main import app
    from farna.settings import Settings, get_settings

    settings = Settings(
        database_url=db_url,
        secret_key=_VALID_32,
        fernet_key=_VALID_32,
        csrf_enabled=False,
        auth_rate_limit_enabled=False,
        redis_url="",
        admin_password="",
    )
    factory = _factory(app_engine)

    async def _override_db_session() -> AsyncGenerator[AsyncSession, None]:
        async with factory() as session:
            yield session

    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[_get_engine] = lambda: app_engine
    app.dependency_overrides[get_shared_session_factory] = lambda: factory
    app.dependency_overrides[get_db_session] = _override_db_session
    app.dependency_overrides[get_plan_context] = lambda: None
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test", timeout=30.0) as client:
        yield client
    app.dependency_overrides.clear()


def _jwt(org_id: uuid.UUID, account_id: uuid.UUID, role: str = "admin") -> str:
    return create_access_token(
        subject=f"user-{account_id.hex[:8]}",
        secret_key=_VALID_32,
        organisation_id=str(org_id),
        account_id=str(account_id),
        org_role=role,
        client_kind="browser",
    )


async def _mint(app_engine: AsyncEngine, *, org_id: uuid.UUID, run_id: uuid.UUID, version_id: uuid.UUID, attempt_id: str) -> object:
    return await default_credential_issuer().issue_agent_bundle_grant(
        session_factory=_factory(app_engine),
        org_id=org_id,
        run_id=run_id,
        node_id=NODE_ID,
        attempt_id=attempt_id,
        agent_version_id=version_id,
        sandbox_timeout=300,
    )


async def _seed_running(
    db_engine: AsyncEngine,
    *,
    org_id: uuid.UUID,
    account_id: uuid.UUID,
    version_id: uuid.UUID,
    bundle_digest: str,
) -> tuple[uuid.UUID, uuid.UUID]:
    agent_id = await _agent_for(db_engine, org_id, version_id)
    _, snapshot_id, run_id = await seed_pipeline_snapshot_run(db_engine, org_id, account_id, agent_id, version_id, bundle_digest=bundle_digest, marker_attempt_key=None)
    real_attempt = attempt_key_for(run_id)
    async with db_engine.begin() as conn:
        await conn.execute(text("UPDATE runs SET sandbox_dispatch_state = :marker WHERE id = :rid"), {"marker": f'{{"state":"dispatching","attempt_key":"{real_attempt}"}}', "rid": str(run_id)})
    return snapshot_id, run_id


async def _agent_for(db_engine: AsyncEngine, org_id: uuid.UUID, version_id: uuid.UUID) -> uuid.UUID:
    async with db_engine.connect() as conn:
        row = (await conn.execute(text("SELECT agent_id FROM agent_versions WHERE id = :vid AND organisation_id = :oid"), {"vid": str(version_id), "oid": str(org_id)})).one()
    return row[0]


async def test_bundle_endpoint_serves_exact_bytes_and_refuses_generic_credentials(
    bundle_client: AsyncClient,
    db_engine: AsyncEngine,
    app_engine: AsyncEngine,
    caplog: pytest.LogCaptureFixture,
) -> None:
    org_id = await seed_org(db_engine)
    account_id = await seed_account(db_engine, org_id)
    agent_id = await seed_agent(db_engine, org_id, account_id)
    version_id, bundle_text, bundle_digest = await seed_bundle_version(db_engine, org_id, agent_id)
    _, run_id = await _seed_running(db_engine, org_id=org_id, account_id=account_id, version_id=version_id, bundle_digest=bundle_digest)
    attempt_id = attempt_key_for(run_id)
    issued = await _mint(app_engine, org_id=org_id, run_id=run_id, version_id=version_id, attempt_id=attempt_id)

    caplog.set_level(logging.INFO, logger="farna")
    response = await bundle_client.get(f"/api/v1/agent-versions/{version_id}/bundle", headers={"Authorization": f"Bearer {issued.secret}"})
    assert response.status_code == 200, response.text
    assert response.content == bundle_text.encode("utf-8")
    assert response.headers["content-type"].startswith("application/json")
    assert response.headers["x-farna-bundle-digest"] == bundle_digest
    assert response.headers["cache-control"] == "no-store"
    fetched = await fetch_audit_rows(db_engine, org_id, "agent_bundle_fetched")
    assert len(fetched) == 1
    assert fetched[0]["payload_json"]["grant_id"] == str(issued.grant_id)

    unauthenticated = await bundle_client.get(f"/api/v1/agent-versions/{version_id}/bundle")
    assert unauthenticated.status_code == 401

    factory = _factory(app_engine)
    async with background_session(org_id, session_factory=factory) as session:
        org_key, org_key_value = await create_api_key(session, org_id=org_id, name="bundle-org-key", role="runner", account_id=account_id)
        run_key, run_key_value = await create_api_key(session, org_id=org_id, name="bundle-run-key", role="runner", account_id=account_id)
        run_key.run_id = run_id
        await session.flush()
    assert org_key.id != run_key.id
    for credential in (org_key_value, run_key_value):
        refused = await bundle_client.get(f"/api/v1/agent-versions/{version_id}/bundle", headers={"Authorization": f"Bearer {credential}"})
        assert refused.status_code == 403
        assert "agent_bundle_grant_required" in refused.text
        assert credential not in refused.text
    jwt_refused = await bundle_client.get(f"/api/v1/agent-versions/{version_id}/bundle", headers={"Authorization": f"Bearer {_jwt(org_id, account_id)}"})
    assert jwt_refused.status_code == 403
    denied = await fetch_audit_rows(db_engine, org_id, "agent_bundle_grant_denied")
    assert len(denied) == 2
    assert all(row["payload_json"]["reason"] == "generic_api_key_refused" for row in denied)

    wrong_version = await bundle_client.get(f"/api/v1/agent-versions/{uuid.uuid4()}/bundle", headers={"Authorization": f"Bearer {issued.secret}"})
    assert wrong_version.status_code == 403
    assert "version_mismatch" in wrong_version.text

    async with db_engine.begin() as conn:
        await conn.execute(text("UPDATE agent_bundle_grants SET expires_at = :past WHERE id = :gid"), {"past": datetime.now(UTC) - timedelta(seconds=1), "gid": str(issued.grant_id)})
    expired = await bundle_client.get(f"/api/v1/agent-versions/{version_id}/bundle", headers={"Authorization": f"Bearer {issued.secret}"})
    assert expired.status_code == 401
    assert "grant_expired" in expired.text

    issued_second = await _mint(app_engine, org_id=org_id, run_id=run_id, version_id=version_id, attempt_id=attempt_id)
    async with db_engine.begin() as conn:
        await conn.execute(text("UPDATE agent_versions SET status = 'archived' WHERE id = :vid"), {"vid": str(version_id)})
    archived = await bundle_client.get(f"/api/v1/agent-versions/{version_id}/bundle", headers={"Authorization": f"Bearer {issued_second.secret}"})
    assert archived.status_code == 403
    assert "version_not_published" in archived.text

    for record in caplog.records:
        assert issued.secret not in record.getMessage()
        assert issued_second.secret not in record.getMessage()
    all_audit = await fetch_audit_rows(db_engine, org_id, "agent_bundle_grant_denied")
    assert all(issued.secret not in str(row) for row in all_audit)
    assert all(issued_second.secret not in str(row) for row in all_audit)


async def test_bundle_endpoint_refuses_pin_mismatch_draft_and_bad_digest(
    bundle_client: AsyncClient,
    db_engine: AsyncEngine,
    app_engine: AsyncEngine,
) -> None:
    org_id = await seed_org(db_engine)
    account_id = await seed_account(db_engine, org_id)
    agent_id = await seed_agent(db_engine, org_id, account_id)
    version_id, _, bundle_digest = await seed_bundle_version(db_engine, org_id, agent_id)
    snapshot_id, run_id = await _seed_running(db_engine, org_id=org_id, account_id=account_id, version_id=version_id, bundle_digest=bundle_digest)
    issued = await _mint(app_engine, org_id=org_id, run_id=run_id, version_id=version_id, attempt_id=attempt_key_for(run_id))

    async with db_engine.begin() as conn:
        await conn.execute(text("UPDATE snapshot_agent_pins SET bundle_digest = :digest WHERE snapshot_id = :sid"), {"digest": "e" * 64, "sid": str(snapshot_id)})
    pin_mismatch = await bundle_client.get(f"/api/v1/agent-versions/{version_id}/bundle", headers={"Authorization": f"Bearer {issued.secret}"})
    assert pin_mismatch.status_code == 403
    assert "snapshot_pin_mismatch" in pin_mismatch.text

    org_two = await seed_org(db_engine)
    account_two = await seed_account(db_engine, org_two)
    agent_two = await seed_agent(db_engine, org_two, account_two)
    draft_version, _, draft_digest = await seed_bundle_version(db_engine, org_two, agent_two, version_no=1, status="draft")
    _, draft_snapshot, draft_run = await seed_pipeline_snapshot_run(db_engine, org_two, account_two, agent_two, draft_version, bundle_digest=draft_digest, marker_attempt_key=None)
    draft_attempt = attempt_key_for(draft_run)
    async with db_engine.begin() as conn:
        await conn.execute(text("UPDATE runs SET sandbox_dispatch_state = :marker WHERE id = :rid"), {"marker": f'{{"state":"dispatching","attempt_key":"{draft_attempt}"}}', "rid": str(draft_run)})
    draft_token, draft_prefix, draft_hash = generate_bundle_token()
    await insert_raw_grant(
        db_engine,
        org_id=org_two,
        run_id=draft_run,
        snapshot_id=draft_snapshot,
        node_id=NODE_ID,
        attempt_id=draft_attempt,
        agent_version_id=draft_version,
        bundle_digest=draft_digest,
        token=draft_token,
        prefix=draft_prefix,
        hashed=draft_hash,
        expires_at=datetime.now(UTC) + timedelta(minutes=5),
    )
    draft_refused = await bundle_client.get(f"/api/v1/agent-versions/{draft_version}/bundle", headers={"Authorization": f"Bearer {draft_token}"})
    assert draft_refused.status_code == 403
    assert "version_not_published" in draft_refused.text

    org_three = await seed_org(db_engine)
    account_three = await seed_account(db_engine, org_three)
    agent_three = await seed_agent(db_engine, org_three, account_three)
    bad_version, bad_text, _ = await seed_bundle_version(db_engine, org_three, agent_three, version_no=1, digest_override="d" * 64)
    _, bad_snapshot, bad_run = await seed_pipeline_snapshot_run(db_engine, org_three, account_three, agent_three, bad_version, bundle_digest="d" * 64, marker_attempt_key=None)
    bad_attempt = attempt_key_for(bad_run)
    async with db_engine.begin() as conn:
        await conn.execute(text("UPDATE runs SET sandbox_dispatch_state = :marker WHERE id = :rid"), {"marker": f'{{"state":"dispatching","attempt_key":"{bad_attempt}"}}', "rid": str(bad_run)})
    bad_token, bad_prefix, bad_hash = generate_bundle_token()
    await insert_raw_grant(
        db_engine,
        org_id=org_three,
        run_id=bad_run,
        snapshot_id=bad_snapshot,
        node_id=NODE_ID,
        attempt_id=bad_attempt,
        agent_version_id=bad_version,
        bundle_digest="d" * 64,
        token=bad_token,
        prefix=bad_prefix,
        hashed=bad_hash,
        expires_at=datetime.now(UTC) + timedelta(minutes=5),
    )
    digest_refused = await bundle_client.get(f"/api/v1/agent-versions/{bad_version}/bundle", headers={"Authorization": f"Bearer {bad_token}"})
    assert digest_refused.status_code == 403
    assert "bundle_digest_mismatch" in digest_refused.text
    assert bad_text


async def test_bundle_endpoint_refuses_invalid_or_secret_bearing_bundle_bytes(
    bundle_client: AsyncClient,
    db_engine: AsyncEngine,
) -> None:
    from farna.core.agent_bundle import canonical_json

    for label, file_content in (
        ("malformed", None),
        ("secret-ref", "key: secretref://vault/key\n"),
        ("literal-secret", "-----BEGIN PRIVATE KEY-----\nabc\n-----END PRIVATE KEY-----\n"),
    ):
        org_id = await seed_org(db_engine)
        account_id = await seed_account(db_engine, org_id)
        agent_id = await seed_agent(db_engine, org_id, account_id)
        candidate_id = uuid.uuid4()
        if file_content is None:
            raw_text = "not-json"
        else:
            raw_text = canonical_json(
                {
                    "schemaVersion": 1,
                    "agentId": "bundle-agent",
                    "agentVersionId": str(candidate_id),
                    "harness": "opencodev1",
                    "personaId": "builder",
                    "modelId": "gpt-4o-mini",
                    "files": [{"path": "personas/builder.yaml", "content": file_content}],
                }
            )
        version_id, _, bundle_digest = await seed_bundle_version(
            db_engine,
            org_id,
            agent_id,
            version_id=candidate_id,
            bundle_text=raw_text,
        )
        snapshot_id, run_id = await _seed_running(db_engine, org_id=org_id, account_id=account_id, version_id=version_id, bundle_digest=bundle_digest)
        token, prefix, hashed = generate_bundle_token()
        await insert_raw_grant(
            db_engine,
            org_id=org_id,
            run_id=run_id,
            snapshot_id=snapshot_id,
            node_id=NODE_ID,
            attempt_id=attempt_key_for(run_id),
            agent_version_id=version_id,
            bundle_digest=bundle_digest,
            token=token,
            prefix=prefix,
            hashed=hashed,
            expires_at=datetime.now(UTC) + timedelta(minutes=5),
        )
        response = await bundle_client.get(f"/api/v1/agent-versions/{version_id}/bundle", headers={"Authorization": f"Bearer {token}"})
        assert response.status_code == 403, label
        assert "bundle_invalid" in response.text


async def test_cancel_endpoint_revokes_bundle_grant_immediately(
    bundle_client: AsyncClient,
    db_engine: AsyncEngine,
    app_engine: AsyncEngine,
) -> None:
    org_id = await seed_org(db_engine)
    account_id = await seed_account(db_engine, org_id)
    agent_id = await seed_agent(db_engine, org_id, account_id)
    version_id, _, bundle_digest = await seed_bundle_version(db_engine, org_id, agent_id)
    _, run_id = await _seed_running(db_engine, org_id=org_id, account_id=account_id, version_id=version_id, bundle_digest=bundle_digest)
    issued = await _mint(app_engine, org_id=org_id, run_id=run_id, version_id=version_id, attempt_id=attempt_key_for(run_id))
    before = await bundle_client.get(f"/api/v1/agent-versions/{version_id}/bundle", headers={"Authorization": f"Bearer {issued.secret}"})
    assert before.status_code == 200

    cancelled = await bundle_client.post(f"/api/v1/runs/{run_id}/cancel", headers={"Authorization": f"Bearer {_jwt(org_id, account_id)}"})
    assert cancelled.status_code == 202, cancelled.text

    after = await bundle_client.get(f"/api/v1/agent-versions/{version_id}/bundle", headers={"Authorization": f"Bearer {issued.secret}"})
    assert after.status_code == 401
    assert "grant_revoked" in after.text
    async with db_engine.connect() as conn:
        row = (await conn.execute(text("SELECT revoked_at, revoked_reason FROM agent_bundle_grants WHERE id = :gid"), {"gid": str(issued.grant_id)})).one()
    assert row[0] is not None
    assert row[1] == "run_teardown"


async def test_bundle_endpoint_refuses_revoked_inactive_attempt_and_other_tenant(
    bundle_client: AsyncClient,
    db_engine: AsyncEngine,
    app_engine: AsyncEngine,
) -> None:
    org_id = await seed_org(db_engine)
    account_id = await seed_account(db_engine, org_id)
    agent_id = await seed_agent(db_engine, org_id, account_id)
    version_id, _, bundle_digest = await seed_bundle_version(db_engine, org_id, agent_id)
    _, run_id = await _seed_running(db_engine, org_id=org_id, account_id=account_id, version_id=version_id, bundle_digest=bundle_digest)
    issued = await _mint(app_engine, org_id=org_id, run_id=run_id, version_id=version_id, attempt_id=attempt_key_for(run_id))
    other_org = await seed_org(db_engine)
    other_account = await seed_account(db_engine, other_org)
    other_agent = await seed_agent(db_engine, other_org, other_account)
    other_version, _, _ = await seed_bundle_version(db_engine, other_org, other_agent)

    foreign_version = await bundle_client.get(f"/api/v1/agent-versions/{other_version}/bundle", headers={"Authorization": f"Bearer {issued.secret}"})
    assert foreign_version.status_code == 403
    assert "version_mismatch" in foreign_version.text

    async with db_engine.begin() as conn:
        await conn.execute(text("UPDATE runs SET sandbox_dispatch_state = :marker WHERE id = :rid"), {"marker": '{"state":"dispatching","attempt_key":"other-attempt"}', "rid": str(run_id)})
    attempt_refused = await bundle_client.get(f"/api/v1/agent-versions/{version_id}/bundle", headers={"Authorization": f"Bearer {issued.secret}"})
    assert attempt_refused.status_code == 403
    assert "attempt_inactive" in attempt_refused.text

    async with db_engine.begin() as conn:
        await conn.execute(text("UPDATE runs SET sandbox_dispatch_state = :marker, status = 'complete' WHERE id = :rid"), {"marker": f'{{"state":"dispatching","attempt_key":"{attempt_key_for(run_id)}"}}', "rid": str(run_id)})
    run_terminal = await bundle_client.get(f"/api/v1/agent-versions/{version_id}/bundle", headers={"Authorization": f"Bearer {issued.secret}"})
    assert run_terminal.status_code == 403
    assert "run_inactive" in run_terminal.text

    _, run_two = await _seed_running(db_engine, org_id=org_id, account_id=account_id, version_id=version_id, bundle_digest=bundle_digest)
    issued_two = await _mint(app_engine, org_id=org_id, run_id=run_two, version_id=version_id, attempt_id=attempt_key_for(run_two))
    async with db_engine.begin() as conn:
        await conn.execute(text("UPDATE agent_bundle_grants SET revoked_at = :now, revoked_reason = 'node_completed' WHERE id = :gid"), {"now": datetime.now(UTC), "gid": str(issued_two.grant_id)})
    revoked_refused = await bundle_client.get(f"/api/v1/agent-versions/{version_id}/bundle", headers={"Authorization": f"Bearer {issued_two.secret}"})
    assert revoked_refused.status_code == 401
    assert "grant_revoked" in revoked_refused.text

    raw_token, raw_prefix, raw_hash = generate_bundle_token()
    assert raw_hash == hash_bundle_token(raw_token)
    invalid_refused = await bundle_client.get(f"/api/v1/agent-versions/{version_id}/bundle", headers={"Authorization": f"Bearer {raw_token}"})
    assert invalid_refused.status_code == 401
    assert raw_prefix
