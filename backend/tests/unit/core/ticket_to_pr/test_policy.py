"""Unit tests for the ticket-to-PR policy decision and enforcement gate (TRK-02)."""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from farna.core.policy_bundle import PolicyOutcome, PolicyRule, parse_baked_bundle
from farna.core.policy_decision import DEFAULT_DENY_REASON, author_policy_bundle, bake_policy_bundle
from farna.core.policy_enforcement import PolicyEnforcementPoint
from farna.core.ticket_to_pr.policy import (
    TICKET_TO_PR_BRANCH_CREATE_ACTION,
    TICKET_TO_PR_POLICY_BUNDLE_ID,
    TICKET_TO_PR_POLICY_BUNDLE_VERSION,
    TICKET_TO_PR_PULL_REQUEST_CREATE_ACTION,
    TICKET_TO_PR_TICKET_LINK_ACTION,
    TICKET_TO_PR_WRITE_ACTIONS,
    PolicyWriteRefusedError,
    TicketToPrPolicyGate,
    baked_ticket_to_pr_policy_bundle,
    ticket_to_pr_policy_bundle,
)
from farna.db.models.base import Base
from farna.db.models.policy_decision import PolicyDecisionRecord

_TABLES = [PolicyDecisionRecord.__table__]


@pytest.fixture
async def policy_session() -> AsyncGenerator[AsyncSession, None]:
    engine: AsyncEngine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=_TABLES))
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as session:
        yield session
    await engine.dispose()


def test_default_ticket_to_pr_bundle_allows_every_write_action() -> None:
    bundle = ticket_to_pr_policy_bundle()
    assert bundle.bundle_id == TICKET_TO_PR_POLICY_BUNDLE_ID
    assert bundle.version == TICKET_TO_PR_POLICY_BUNDLE_VERSION
    assert tuple(rule.action for rule in bundle.rules) == TICKET_TO_PR_WRITE_ACTIONS
    assert all(rule.effect is PolicyOutcome.ALLOW for rule in bundle.rules)
    assert bundle.rules[0].action == TICKET_TO_PR_BRANCH_CREATE_ACTION
    assert bundle.rules[1].action == TICKET_TO_PR_PULL_REQUEST_CREATE_ACTION
    assert bundle.rules[2].action == TICKET_TO_PR_TICKET_LINK_ACTION


def test_baked_ticket_to_pr_bundle_round_trips_with_matching_digest() -> None:
    bundle = ticket_to_pr_policy_bundle()
    baked = parse_baked_bundle(baked_ticket_to_pr_policy_bundle(), expected_digest=bundle.digest)
    assert baked.bundle_id == bundle.bundle_id
    assert baked.version == bundle.version
    assert baked.digest == bundle.digest
    assert baked.rules == bundle.rules


def test_gate_requires_an_authored_bundle() -> None:
    with pytest.raises(TypeError):
        TicketToPrPolicyGate(object())  # type: ignore[arg-type]  # deliberately invalid argument to exercise the runtime guard


async def test_authorize_records_an_allowing_decision_and_enforces_it(policy_session: AsyncSession) -> None:
    gate = TicketToPrPolicyGate.default()
    organisation_id = uuid.uuid4()
    subject = f"run:{uuid.uuid4()}"
    authorization = await gate.authorize(
        policy_session,
        organisation_id=organisation_id,
        subject=subject,
        action=TICKET_TO_PR_BRANCH_CREATE_ACTION,
    )
    await policy_session.flush()
    assert authorization.outcome is PolicyOutcome.ALLOW
    assert authorization.reason == "matched_policy_rule:allow-source-host-branch-create"
    assert authorization.policy_bundle_id == TICKET_TO_PR_POLICY_BUNDLE_ID
    assert authorization.policy_bundle_version == TICKET_TO_PR_POLICY_BUNDLE_VERSION
    assert authorization.policy_bundle_digest == gate.bundle.digest
    assert authorization.enforcement.outcome is PolicyOutcome.ALLOW
    assert authorization.enforcement.bundle_digest == gate.bundle.digest
    row = await policy_session.get(PolicyDecisionRecord, authorization.decision_id)
    assert row is not None
    assert row.organisation_id == organisation_id
    assert row.subject == subject
    assert row.action == TICKET_TO_PR_BRANCH_CREATE_ACTION
    assert row.outcome == "allow"
    assert row.policy_bundle_digest == gate.bundle.digest


async def test_authorize_refuses_write_when_no_rule_matches(policy_session: AsyncSession) -> None:
    gate = TicketToPrPolicyGate(author_policy_bundle(bundle_id="empty-write-policy", version="1", rules=()))
    with pytest.raises(PolicyWriteRefusedError) as excinfo:
        await gate.authorize(
            policy_session,
            organisation_id=uuid.uuid4(),
            subject="run:no-rule",
            action=TICKET_TO_PR_BRANCH_CREATE_ACTION,
        )
    error = excinfo.value
    assert error.action == TICKET_TO_PR_BRANCH_CREATE_ACTION
    assert error.reason == DEFAULT_DENY_REASON
    assert error.decision_id is not None
    row = await policy_session.get(PolicyDecisionRecord, error.decision_id)
    assert row is not None
    assert row.outcome == "deny"
    assert row.reason == DEFAULT_DENY_REASON


async def test_authorize_refuses_write_when_rule_denies_it(policy_session: AsyncSession) -> None:
    bundle = author_policy_bundle(
        bundle_id="deny-write-policy",
        version="1",
        rules=(
            PolicyRule(
                rule_id="deny-source-host-branch-create",
                action=TICKET_TO_PR_BRANCH_CREATE_ACTION,
                effect=PolicyOutcome.DENY,
            ),
        ),
    )
    with pytest.raises(PolicyWriteRefusedError) as excinfo:
        await TicketToPrPolicyGate(bundle).authorize(
            policy_session,
            organisation_id=uuid.uuid4(),
            subject="run:denied",
            action=TICKET_TO_PR_BRANCH_CREATE_ACTION,
        )
    assert excinfo.value.reason == "matched_policy_rule:deny-source-host-branch-create"


async def test_authorize_refuses_when_enforcement_bundle_does_not_match(
    policy_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gate = TicketToPrPolicyGate.default()
    other_bundle = parse_baked_bundle(
        bake_policy_bundle(
            author_policy_bundle(
                bundle_id="other-ticket-to-pr-policy",
                version="9",
                rules=(
                    PolicyRule(
                        rule_id="other-allow",
                        action=TICKET_TO_PR_BRANCH_CREATE_ACTION,
                        effect=PolicyOutcome.ALLOW,
                    ),
                ),
            ),
        ),
    )
    monkeypatch.setattr(gate, "_enforcement_point", PolicyEnforcementPoint(other_bundle))
    with pytest.raises(PolicyWriteRefusedError) as excinfo:
        await gate.authorize(
            policy_session,
            organisation_id=uuid.uuid4(),
            subject="run:mismatch",
            action=TICKET_TO_PR_BRANCH_CREATE_ACTION,
        )
    assert excinfo.value.reason == "outcome_bundle_mismatch"
