"""FAR-3521 - real-Postgres bundle grant mint, fetch, RLS, revocation and sweep."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from farna.core import run_teardown
from farna.core.agent_bundle_grants import (
    AgentBundleGrantDeniedError,
    AgentBundleGrantError,
    fetch_agent_bundle_with_grant,
    hash_bundle_token,
    revoke_agent_bundle_grant_sweep,
    revoke_agent_bundle_grants_for_attempt,
)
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


def _factory(engine: AsyncEngine) -> async_sessionmaker:
    return async_sessionmaker(engine, expire_on_commit=False)


async def _mint(factory: async_sessionmaker, *, org_id: uuid.UUID, run_id: uuid.UUID, version_id: uuid.UUID, attempt_id: str) -> object:
    return await default_credential_issuer().issue_agent_bundle_grant(
        session_factory=factory,
        org_id=org_id,
        run_id=run_id,
        node_id=NODE_ID,
        attempt_id=attempt_id,
        agent_version_id=version_id,
        sandbox_timeout=300,
    )


async def test_mint_fetch_scope_refusals_and_audit_pg(db_engine: AsyncEngine, app_engine: AsyncEngine) -> None:
    org_id = await seed_org(db_engine)
    account_id = await seed_account(db_engine, org_id)
    agent_id = await seed_agent(db_engine, org_id, account_id)
    version_id, bundle_text, bundle_digest = await seed_bundle_version(db_engine, org_id, agent_id)
    _, snapshot_id, run_id = await seed_pipeline_snapshot_run(db_engine, org_id, account_id, agent_id, version_id, bundle_digest=bundle_digest, marker_attempt_key=None)
    real_attempt = attempt_key_for(run_id)
    async with db_engine.begin() as conn:
        await conn.execute(text("UPDATE runs SET sandbox_dispatch_state = :marker WHERE id = :rid"), {"marker": f'{{"state":"dispatching","attempt_key":"{real_attempt}","provider":"e2b"}}', "rid": str(run_id)})
    factory = _factory(app_engine)
    issued = await _mint(factory, org_id=org_id, run_id=run_id, version_id=version_id, attempt_id=real_attempt)
    assert issued.secret.startswith("abg_")
    assert issued.attempt_id == real_attempt
    assert issued.bundle_digest == bundle_digest
    assert issued.run_id == run_id
    assert issued.node_id == NODE_ID
    assert issued.agent_version_id == version_id
    ttl_seconds = (issued.expires_at - datetime.now(UTC)).total_seconds()
    assert ttl_seconds <= 360
    assert ttl_seconds > 0

    async with db_engine.connect() as conn:
        row = (
            await conn.execute(
                text("SELECT lookup_prefix, hashed_secret, revoked_at FROM agent_bundle_grants WHERE id = :gid"),
                {"gid": str(issued.grant_id)},
            )
        ).one()
    assert row[0] == issued.secret[4:12]
    assert row[1] == hash_bundle_token(issued.secret)
    assert issued.secret not in row[1]
    assert row[2] is None

    minted_audit = await fetch_audit_rows(db_engine, org_id, "agent_bundle_grant_minted")
    assert len(minted_audit) == 1
    minted_payload = minted_audit[0]["payload_json"]
    assert minted_payload["bundle_digest"] == bundle_digest
    assert minted_payload["run_id"] == str(run_id)
    assert issued.secret not in str(minted_payload)

    result = await fetch_agent_bundle_with_grant(factory, org_id=org_id, token=issued.secret, version_id=version_id)
    assert result.bundle_bytes == bundle_text.encode("utf-8")
    assert result.bundle_digest == bundle_digest
    fetched_audit = await fetch_audit_rows(db_engine, org_id, "agent_bundle_fetched")
    assert len(fetched_audit) == 1
    assert fetched_audit[0]["payload_json"]["grant_id"] == str(issued.grant_id)
    assert issued.secret not in str(fetched_audit[0])

    with pytest.raises(AgentBundleGrantDeniedError) as wrong_version:
        await fetch_agent_bundle_with_grant(factory, org_id=org_id, token=issued.secret, version_id=uuid.uuid4())
    assert wrong_version.value.reason == "version_mismatch"

    async with db_engine.begin() as conn:
        await conn.execute(text("UPDATE runs SET sandbox_dispatch_state = :marker WHERE id = :rid"), {"marker": '{"state":"dispatching","attempt_key":"other"}', "rid": str(run_id)})
    with pytest.raises(AgentBundleGrantDeniedError) as inactive_attempt:
        await fetch_agent_bundle_with_grant(factory, org_id=org_id, token=issued.secret, version_id=version_id)
    assert inactive_attempt.value.reason == "attempt_inactive"
    async with db_engine.begin() as conn:
        await conn.execute(text("UPDATE runs SET sandbox_dispatch_state = :marker WHERE id = :rid"), {"marker": f'{{"state":"dispatching","attempt_key":"{real_attempt}"}}', "rid": str(run_id)})

    async with db_engine.begin() as conn:
        await conn.execute(text("UPDATE snapshot_agent_pins SET bundle_digest = :digest WHERE snapshot_id = :sid"), {"digest": "c" * 64, "sid": str(snapshot_id)})
    with pytest.raises(AgentBundleGrantDeniedError) as pin_mismatch:
        await fetch_agent_bundle_with_grant(factory, org_id=org_id, token=issued.secret, version_id=version_id)
    assert pin_mismatch.value.reason == "snapshot_pin_mismatch"
    async with db_engine.begin() as conn:
        await conn.execute(text("UPDATE snapshot_agent_pins SET bundle_digest = :digest WHERE snapshot_id = :sid"), {"digest": bundle_digest, "sid": str(snapshot_id)})

    org_b = await seed_org(db_engine)
    with pytest.raises(AgentBundleGrantDeniedError) as cross_tenant:
        await fetch_agent_bundle_with_grant(factory, org_id=org_b, token=issued.secret, version_id=version_id)
    assert cross_tenant.value.reason == "grant_invalid"
    async with background_session(org_b, session_factory=factory) as session:
        visible = (await session.execute(text("SELECT id FROM agent_bundle_grants"))).scalars().all()
    assert not visible

    revoked_count = 0
    async with background_session(org_id, session_factory=factory) as session:
        revoked_count = await revoke_agent_bundle_grants_for_attempt(session, org_id=org_id, run_id=run_id, attempt_id=real_attempt, reason="node_completed")
    assert revoked_count == 1
    with pytest.raises(AgentBundleGrantDeniedError) as revoked:
        await fetch_agent_bundle_with_grant(factory, org_id=org_id, token=issued.secret, version_id=version_id)
    assert revoked.value.reason == "grant_revoked"
    assert revoked.value.http_status == 401
    denied_audit = await fetch_audit_rows(db_engine, org_id, "agent_bundle_grant_denied")
    assert len(denied_audit) >= 4
    assert all(issued.secret not in str(row) for row in denied_audit)

    issued_after_revoke = await _mint(factory, org_id=org_id, run_id=run_id, version_id=version_id, attempt_id=real_attempt)
    async with db_engine.begin() as conn:
        await conn.execute(text("UPDATE agent_versions SET status = 'archived' WHERE id = :vid"), {"vid": str(version_id)})
    with pytest.raises(AgentBundleGrantDeniedError) as archived:
        await fetch_agent_bundle_with_grant(factory, org_id=org_id, token=issued_after_revoke.secret, version_id=version_id)
    assert archived.value.reason == "version_not_published"


async def test_mint_is_fail_closed_on_terminal_attempt_missing_pin_and_unpublished_pg(db_engine: AsyncEngine, app_engine: AsyncEngine) -> None:
    org_id = await seed_org(db_engine)
    account_id = await seed_account(db_engine, org_id)
    agent_id = await seed_agent(db_engine, org_id, account_id)
    version_id, _, bundle_digest = await seed_bundle_version(db_engine, org_id, agent_id)
    factory = _factory(app_engine)

    terminal_attempt = attempt_key_for(uuid.uuid4())
    _, _, terminal_run = await seed_pipeline_snapshot_run(db_engine, org_id, account_id, agent_id, version_id, bundle_digest=bundle_digest, run_status="complete", marker_attempt_key=terminal_attempt)
    with pytest.raises(AgentBundleGrantError, match="agent_bundle_run_terminal"):
        await _mint(factory, org_id=org_id, run_id=terminal_run, version_id=version_id, attempt_id=terminal_attempt)

    inactive_attempt = attempt_key_for(uuid.uuid4())
    _, _, inactive_run = await seed_pipeline_snapshot_run(db_engine, org_id, account_id, agent_id, version_id, bundle_digest=bundle_digest, marker_attempt_key=None)
    with pytest.raises(AgentBundleGrantError, match="agent_bundle_attempt_inactive"):
        await _mint(factory, org_id=org_id, run_id=inactive_run, version_id=version_id, attempt_id=inactive_attempt)

    attempt_id = attempt_key_for(uuid.uuid4())
    _, snapshot_id, run_id = await seed_pipeline_snapshot_run(db_engine, org_id, account_id, agent_id, version_id, bundle_digest=bundle_digest, marker_attempt_key=attempt_id)
    real_attempt = attempt_key_for(run_id)
    async with db_engine.begin() as conn:
        await conn.execute(text("UPDATE runs SET sandbox_dispatch_state = :marker WHERE id = :rid"), {"marker": f'{{"state":"dispatching","attempt_key":"{real_attempt}"}}', "rid": str(run_id)})
    other_version_id, _, _ = await seed_bundle_version(db_engine, org_id, agent_id, version_no=2)
    with pytest.raises(AgentBundleGrantError, match="agent_bundle_pin_mismatch"):
        await _mint(factory, org_id=org_id, run_id=run_id, version_id=other_version_id, attempt_id=real_attempt)

    draft_version_id, _, draft_digest = await seed_bundle_version(db_engine, org_id, agent_id, version_no=3, status="draft")
    draft_attempt = attempt_key_for(uuid.uuid4())
    _, draft_snapshot, draft_run = await seed_pipeline_snapshot_run(db_engine, org_id, account_id, agent_id, draft_version_id, bundle_digest=draft_digest, marker_attempt_key=draft_attempt)
    draft_real_attempt = attempt_key_for(draft_run)
    async with db_engine.begin() as conn:
        await conn.execute(text("UPDATE runs SET sandbox_dispatch_state = :marker WHERE id = :rid"), {"marker": f'{{"state":"dispatching","attempt_key":"{draft_real_attempt}"}}', "rid": str(draft_run)})
    with pytest.raises(AgentBundleGrantError, match="agent_bundle_version_not_published"):
        await _mint(factory, org_id=org_id, run_id=draft_run, version_id=draft_version_id, attempt_id=draft_real_attempt)

    mismatch_version_id, mismatch_text, _ = await seed_bundle_version(db_engine, org_id, agent_id, version_no=4, digest_override="d" * 64)
    mismatch_attempt = attempt_key_for(uuid.uuid4())
    _, _, mismatch_run = await seed_pipeline_snapshot_run(db_engine, org_id, account_id, agent_id, mismatch_version_id, bundle_digest="d" * 64, marker_attempt_key=mismatch_attempt)
    mismatch_real_attempt = attempt_key_for(mismatch_run)
    async with db_engine.begin() as conn:
        await conn.execute(text("UPDATE runs SET sandbox_dispatch_state = :marker WHERE id = :rid"), {"marker": f'{{"state":"dispatching","attempt_key":"{mismatch_real_attempt}"}}', "rid": str(mismatch_run)})
    with pytest.raises(AgentBundleGrantError, match="agent_bundle_digest_mismatch"):
        await _mint(factory, org_id=org_id, run_id=mismatch_run, version_id=mismatch_version_id, attempt_id=mismatch_real_attempt)
    assert snapshot_id != draft_snapshot
    assert mismatch_text


async def test_teardown_and_sweep_revoke_grants_pg(db_engine: AsyncEngine, app_engine: AsyncEngine) -> None:
    org_id = await seed_org(db_engine)
    account_id = await seed_account(db_engine, org_id)
    agent_id = await seed_agent(db_engine, org_id, account_id)
    version_id, _, bundle_digest = await seed_bundle_version(db_engine, org_id, agent_id)
    factory = _factory(app_engine)

    attempt_one = attempt_key_for(uuid.uuid4())
    _, _, run_one = await seed_pipeline_snapshot_run(db_engine, org_id, account_id, agent_id, version_id, bundle_digest=bundle_digest, marker_attempt_key=attempt_one)
    real_one = attempt_key_for(run_one)
    async with db_engine.begin() as conn:
        await conn.execute(text("UPDATE runs SET sandbox_dispatch_state = :marker WHERE id = :rid"), {"marker": f'{{"state":"dispatching","attempt_key":"{real_one}"}}', "rid": str(run_one)})
    issued_one = await _mint(factory, org_id=org_id, run_id=run_one, version_id=version_id, attempt_id=real_one)

    revoked = await run_teardown._revoke_credentials(run_id=run_one, org_id=org_id, session_factory=factory)
    assert revoked >= 1
    async with db_engine.connect() as conn:
        row = (await conn.execute(text("SELECT revoked_at, revoked_reason FROM agent_bundle_grants WHERE id = :gid"), {"gid": str(issued_one.grant_id)})).one()
    assert row[0] is not None
    assert row[1] == "run_teardown"

    attempt_two = attempt_key_for(uuid.uuid4())
    _, snapshot_two, run_two = await seed_pipeline_snapshot_run(db_engine, org_id, account_id, agent_id, version_id, bundle_digest=bundle_digest, marker_attempt_key=attempt_two)
    real_two = attempt_key_for(run_two)
    async with db_engine.begin() as conn:
        await conn.execute(text("UPDATE runs SET sandbox_dispatch_state = :marker WHERE id = :rid"), {"marker": f'{{"state":"dispatching","attempt_key":"{real_two}"}}', "rid": str(run_two)})
    issued_two = await _mint(factory, org_id=org_id, run_id=run_two, version_id=version_id, attempt_id=real_two)

    expired_token = "abg_" + "z" * 32
    expired_prefix = expired_token[4:12]
    expired_hash = hash_bundle_token(expired_token)
    expired_grant_id = await insert_raw_grant(
        db_engine,
        org_id=org_id,
        run_id=run_two,
        snapshot_id=snapshot_two,
        node_id=NODE_ID,
        attempt_id=f"{real_two}:expired",
        agent_version_id=version_id,
        bundle_digest=bundle_digest,
        token=expired_token,
        prefix=expired_prefix,
        hashed=expired_hash,
        expires_at=datetime.now(UTC) - timedelta(seconds=5),
    )
    async with db_engine.begin() as conn:
        await conn.execute(text("UPDATE runs SET status = 'complete' WHERE id = :rid"), {"rid": str(run_two)})

    sweep = await revoke_agent_bundle_grant_sweep(factory, org_ids=[org_id])
    assert sweep["errors"] == 0
    assert sweep["revoked"] >= 2
    async with db_engine.connect() as conn:
        rows = (
            await conn.execute(
                text("SELECT id, revoked_reason FROM agent_bundle_grants WHERE id IN (:a, :b)"),
                {"a": str(issued_two.grant_id), "b": str(expired_grant_id)},
            )
        ).all()
    reasons = {str(row[0]): row[1] for row in rows}
    assert reasons[str(issued_two.grant_id)] == "sweep"
    assert reasons[str(expired_grant_id)] == "sweep"
