"""Unit tests for the governed ticket-to-PR loop service (TRK-02/TRK-03)."""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from farna.core.check_engine.evidence_layer import append_evidence
from farna.core.policy_bundle import PolicyOutcome, PolicyRule
from farna.core.policy_decision import author_policy_bundle
from farna.core.ticket_to_pr import service
from farna.core.ticket_to_pr.evidence import (
    DEDUPE_OUTCOME_CREATED,
    DEDUPE_OUTCOME_DEDUPLICATED,
    DEDUPE_OUTCOME_EVIDENCE_KEY,
    PULL_REQUEST_EVIDENCE_KEY,
    TICKET_LINKAGE_EVIDENCE_KEY,
)
from farna.core.ticket_to_pr.policy import (
    TICKET_TO_PR_BRANCH_CREATE_ACTION,
    TICKET_TO_PR_WRITE_ACTIONS,
    PolicyWriteRefusedError,
    TicketToPrPolicyGate,
)
from farna.core.ticket_to_pr.service import (
    TicketToPrEvidenceError,
    TicketToPrIncompleteDeliveryError,
    TicketToPrInputError,
    branch_name_for_ticket,
    execute_governed_ticket_to_pr,
    read_ticket_to_pr_evidence,
)
from farna.db.models.base import Base
from farna.db.models.evidence import Evidence
from farna.db.models.organisation import Organisation
from farna.db.models.policy_decision import PolicyDecisionRecord
from farna.db.models.run import Run
from farna.db.models.ticket_to_pr import (
    DELIVERY_STATUS_COMPLETED,
    DELIVERY_STATUS_PENDING,
    TicketToPrDelivery,
)

_ORG = uuid.UUID("00000000-0000-0000-0000-0000000000c1")
_REPO = "acme/repo"
_PR_URL = "https://github.com/acme/repo/pull/7"
_TICKET_REF = "FAR-3388"
_BRANCH = "farna/ticket/far-3388"
_TABLES = [
    Organisation.__table__,
    Run.__table__,
    TicketToPrDelivery.__table__,
    PolicyDecisionRecord.__table__,
    Evidence.__table__,
]


class FakeTracker:
    """Tracking double for the tracker port protocol."""

    def __init__(self, *, ticket: dict[str, Any] | None = None, link: dict[str, Any] | None = None) -> None:
        self.ticket = (
            ticket
            if ticket is not None
            else {
                "id": "issue-uuid",
                "identifier": _TICKET_REF,
                "title": "Record ticket-to-PR evidence",
                "status": "In Progress",
                "link": "https://linear.app/acme/issue/FAR-3388",
            }
        )
        self.link = link if link is not None else {"comment_id": "comment-1", "body": "[Farna Control] Linked pull request"}
        self.read_calls: list[str] = []
        self.link_calls: list[tuple[str, str]] = []

    async def read_ticket(self, issue_ref: str) -> dict[str, Any]:
        self.read_calls.append(issue_ref)
        return dict(self.ticket)

    async def link_ticket(self, issue_ref: str, pull_request_url: str) -> dict[str, Any]:
        self.link_calls.append((issue_ref, pull_request_url))
        return dict(self.link)


class FakeSourceHost:
    """Tracking double for the source-host port protocol."""

    def __init__(
        self,
        *,
        branch: dict[str, Any] | None = None,
        pull_request: dict[str, Any] | None = None,
    ) -> None:
        self.branch = branch if branch is not None else {"ref": f"refs/heads/{_BRANCH}", "object": {"sha": "a" * 40}}
        self.pull_request = (
            pull_request
            if pull_request is not None
            else {
                "html_url": _PR_URL,
                "number": 7,
                "state": "open",
                "head": {"ref": _BRANCH},
                "base": {"ref": "main", "repo": {"full_name": _REPO}},
            }
        )
        self.branch_calls: list[tuple[str, str, str]] = []
        self.pull_request_calls: list[tuple[str, str, str, str]] = []

    async def create_branch(self, repo: str, branch: str, *, from_ref: str = "main") -> dict[str, Any]:
        self.branch_calls.append((repo, branch, from_ref))
        return dict(self.branch)

    async def create_pull_request(
        self,
        repo: str,
        title: str,
        *,
        head: str,
        base: str,
        body: str | None = None,
        draft: bool | None = None,
    ) -> dict[str, Any]:
        del body, draft
        self.pull_request_calls.append((repo, title, head, base))
        return dict(self.pull_request)


@pytest.fixture
async def service_session() -> AsyncGenerator[AsyncSession, None]:
    engine: AsyncEngine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=_TABLES))
        await conn.exec_driver_sql("PRAGMA foreign_keys = OFF")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as session:
        yield session
    await engine.dispose()


async def _seed_org(session: AsyncSession) -> uuid.UUID:
    existing = await session.get(Organisation, _ORG)
    if existing is None:
        session.add(Organisation(id=_ORG, name="Ticket To PR Org", slug="ticket-to-pr-org"))
        await session.flush()
    return _ORG


async def _seed_run(
    session: AsyncSession,
    *,
    run_number: int = 1,
    work_item_refs: list[Any] | None = None,
) -> Run:
    await _seed_org(session)
    refs = [{"kind": "linear", "ref": _TICKET_REF, "source": "derived"}] if work_item_refs is None else work_item_refs
    run = Run(
        id=uuid.uuid4(),
        organisation_id=_ORG,
        pipeline_id=uuid.uuid4(),
        snapshot_id=uuid.uuid4(),
        trigger_type="webhook",
        run_number=run_number,
        input_hash="a" * 64,
        langgraph_thread_id=str(uuid.uuid4()),
        work_item_refs=refs,
    )
    session.add(run)
    await session.flush()
    return run


def _ticket_ref_evidence(evidence: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {record["field"]: record for record in evidence["provenance"]}


def test_branch_name_validation_and_deterministic_value() -> None:
    assert branch_name_for_ticket(_TICKET_REF) == _BRANCH
    with pytest.raises(TicketToPrInputError) as empty_error:
        branch_name_for_ticket("   ")
    assert empty_error.value.error_code == "ticket_to_pr.ticket_ref_required"
    with pytest.raises(TicketToPrInputError) as unusable_error:
        branch_name_for_ticket("---")
    assert unusable_error.value.error_code == "ticket_to_pr.branch_name_empty"


async def test_execute_requires_a_repository_reference(service_session: AsyncSession) -> None:
    run = await _seed_run(service_session)
    with pytest.raises(TicketToPrInputError) as excinfo:
        await execute_governed_ticket_to_pr(
            service_session,
            run=run,
            tracker=FakeTracker(),
            source_host=FakeSourceHost(),
            repository="   ",
        )
    assert excinfo.value.error_code == "ticket_to_pr.repository_required"


async def test_execute_requires_a_canonical_work_item_ref(service_session: AsyncSession) -> None:
    run = await _seed_run(
        service_session,
        work_item_refs=[None, {"kind": "", "ref": ""}],
    )
    with pytest.raises(TicketToPrInputError) as excinfo:
        await execute_governed_ticket_to_pr(
            service_session,
            run=run,
            tracker=FakeTracker(),
            source_host=FakeSourceHost(),
            repository=_REPO,
        )
    assert excinfo.value.error_code == "ticket_to_pr.ticket_ref_missing"

    run.work_item_refs = None
    await service_session.flush()
    with pytest.raises(TicketToPrInputError) as null_refs_exc:
        await execute_governed_ticket_to_pr(
            service_session,
            run=run,
            tracker=FakeTracker(),
            source_host=FakeSourceHost(),
            repository=_REPO,
        )
    assert null_refs_exc.value.error_code == "ticket_to_pr.ticket_ref_missing"


async def test_execute_skips_malformed_work_item_refs_and_uses_the_canonical_pair(service_session: AsyncSession) -> None:
    run = await _seed_run(
        service_session,
        work_item_refs=[None, {"kind": "", "ref": ""}, {"kind": "linear", "ref": "far 3388"}],
    )
    tracker = FakeTracker()
    outcome = await execute_governed_ticket_to_pr(
        service_session,
        run=run,
        tracker=tracker,
        source_host=FakeSourceHost(),
        repository=_REPO,
    )
    assert outcome.ticket_ref == _TICKET_REF
    assert tracker.read_calls == [_TICKET_REF]


async def test_execute_records_linkage_pr_evidence_and_policy_decisions(service_session: AsyncSession) -> None:
    run = await _seed_run(service_session)
    tracker = FakeTracker()
    source_host = FakeSourceHost()
    outcome = await execute_governed_ticket_to_pr(
        service_session,
        run=run,
        tracker=tracker,
        source_host=source_host,
        repository=f"  {_REPO}  ",
    )
    assert outcome.ticket_ref == _TICKET_REF
    assert outcome.repository == _REPO
    assert outcome.branch_name == _BRANCH
    assert outcome.pull_request_url == _PR_URL
    assert outcome.pull_request_number == 7
    assert outcome.deduplicated is False
    assert outcome.dedupe_outcome == DEDUPE_OUTCOME_CREATED
    assert len(outcome.policy_decision_ids) == len(TICKET_TO_PR_WRITE_ACTIONS)
    assert tracker.read_calls == [_TICKET_REF]
    assert tracker.link_calls == [(_TICKET_REF, _PR_URL)]
    assert source_host.branch_calls == [(_REPO, _BRANCH, "main")]
    assert source_host.pull_request_calls == [(_REPO, f"{_TICKET_REF}: Record ticket-to-PR evidence", _BRANCH, "main")]

    delivery = (await service_session.execute(select(TicketToPrDelivery))).scalar_one()
    assert delivery.status == DELIVERY_STATUS_COMPLETED
    assert delivery.ticket_ref == _TICKET_REF
    assert delivery.repository == _REPO
    assert delivery.branch_name == _BRANCH
    assert delivery.pull_request_url == _PR_URL
    assert delivery.pull_request_number == 7
    assert delivery.first_run_id == run.id
    assert delivery.policy_decision_ids == list(outcome.policy_decision_ids)
    assert delivery.completed_at is not None
    assert delivery.ticket_linkage_evidence == dict(outcome.ticket_linkage_evidence)
    assert delivery.pull_request_evidence == dict(outcome.pull_request_evidence)

    decisions = (await service_session.execute(select(PolicyDecisionRecord))).scalars().all()
    assert len(decisions) == len(TICKET_TO_PR_WRITE_ACTIONS)
    assert {row.action for row in decisions} == set(TICKET_TO_PR_WRITE_ACTIONS)
    assert all(row.outcome == "allow" for row in decisions)
    assert all(row.subject == f"run:{run.id}" for row in decisions)

    evidence = await read_ticket_to_pr_evidence(service_session, organisation_id=_ORG, run_id=run.id)
    assert set(evidence) == {
        TICKET_LINKAGE_EVIDENCE_KEY,
        PULL_REQUEST_EVIDENCE_KEY,
        DEDUPE_OUTCOME_EVIDENCE_KEY,
    }
    linkage_records = _ticket_ref_evidence(evidence[TICKET_LINKAGE_EVIDENCE_KEY])
    assert linkage_records["link_comment_id"]["value"] == "comment-1"
    pr_records = _ticket_ref_evidence(evidence[PULL_REQUEST_EVIDENCE_KEY])
    assert pr_records["branch_name"]["provenance_class"] == "derived"
    assert pr_records["pull_request_url"]["value"] == _PR_URL
    dedupe_records = _ticket_ref_evidence(evidence[DEDUPE_OUTCOME_EVIDENCE_KEY])
    assert dedupe_records["outcome"]["value"] == DEDUPE_OUTCOME_CREATED
    assert evidence[DEDUPE_OUTCOME_EVIDENCE_KEY]["first_run_id"] == str(run.id)


async def test_execute_records_unavailable_fields_when_responses_omit_them(service_session: AsyncSession) -> None:
    run = await _seed_run(service_session)
    tracker = FakeTracker(ticket={"id": "issue-uuid"}, link={})
    source_host = FakeSourceHost(
        branch={},
        pull_request={
            "url": _PR_URL,
            "number": "8",
            "head": "not-a-mapping",
            "base": {"ref": "", "repo": {}},
        },
    )
    outcome = await execute_governed_ticket_to_pr(
        service_session,
        run=run,
        tracker=tracker,
        source_host=source_host,
        repository=_REPO,
    )
    assert outcome.pull_request_url == _PR_URL
    assert outcome.pull_request_number == 8
    assert source_host.pull_request_calls[0][1] == _TICKET_REF
    linkage_records = _ticket_ref_evidence(dict(outcome.ticket_linkage_evidence))
    assert linkage_records["ticket_identifier"]["value"] == "issue-uuid"
    assert linkage_records["ticket_title"]["provenance_class"] == "unavailable"
    assert linkage_records["link_comment_id"]["provenance_class"] == "unavailable"
    pr_records = _ticket_ref_evidence(dict(outcome.pull_request_evidence))
    assert pr_records["branch_ref"]["provenance_class"] == "unavailable"
    assert pr_records["pull_request_number"]["value"] == "8"
    assert pr_records["pull_request_state"]["provenance_class"] == "unavailable"
    assert pr_records["repository"]["provenance_class"] == "unavailable"


async def test_execute_refuses_write_without_an_allowing_policy_decision(service_session: AsyncSession) -> None:
    run = await _seed_run(service_session)
    tracker = FakeTracker()
    source_host = FakeSourceHost()
    denying_gate = TicketToPrPolicyGate(author_policy_bundle(bundle_id="no-write-rules", version="1", rules=()))
    with pytest.raises(PolicyWriteRefusedError) as excinfo:
        await execute_governed_ticket_to_pr(
            service_session,
            run=run,
            tracker=tracker,
            source_host=source_host,
            repository=_REPO,
            policy_gate=denying_gate,
        )
    assert excinfo.value.action == TICKET_TO_PR_BRANCH_CREATE_ACTION
    assert excinfo.value.reason == "no_matching_policy_rule"
    assert not tracker.read_calls
    assert not tracker.link_calls
    assert not source_host.branch_calls
    assert not source_host.pull_request_calls
    delivery_count = (await service_session.execute(select(func.count()).select_from(TicketToPrDelivery))).scalar_one()
    assert delivery_count == 0
    decisions = (await service_session.execute(select(PolicyDecisionRecord))).scalars().all()
    assert len(decisions) == 1
    assert decisions[0].outcome == "deny"


async def test_execute_refuses_a_partial_policy_bundle_before_any_external_write(service_session: AsyncSession) -> None:
    run = await _seed_run(service_session)
    tracker = FakeTracker()
    source_host = FakeSourceHost()
    partial_bundle = author_policy_bundle(
        bundle_id="branch-only-write-policy",
        version="1",
        rules=(
            PolicyRule(
                rule_id="allow-branch-create",
                action=TICKET_TO_PR_BRANCH_CREATE_ACTION,
                effect=PolicyOutcome.ALLOW,
            ),
        ),
    )
    with pytest.raises(PolicyWriteRefusedError) as excinfo:
        await execute_governed_ticket_to_pr(
            service_session,
            run=run,
            tracker=tracker,
            source_host=source_host,
            repository=_REPO,
            policy_gate=TicketToPrPolicyGate(partial_bundle),
        )
    assert excinfo.value.action == TICKET_TO_PR_WRITE_ACTIONS[1]
    assert not tracker.read_calls
    assert not source_host.branch_calls
    assert not source_host.pull_request_calls


async def test_execute_refuses_when_pull_request_response_omits_the_url(service_session: AsyncSession) -> None:
    run = await _seed_run(service_session)
    tracker = FakeTracker()
    source_host = FakeSourceHost(pull_request={"number": 7})
    with pytest.raises(TicketToPrEvidenceError) as excinfo:
        await execute_governed_ticket_to_pr(
            service_session,
            run=run,
            tracker=tracker,
            source_host=source_host,
            repository=_REPO,
        )
    assert excinfo.value.error_code == "ticket_to_pr.pull_request_url_missing"
    assert len(source_host.branch_calls) == 1
    assert not tracker.link_calls


async def test_repeated_execution_deduplicates_to_one_delivery_and_records_outcome(service_session: AsyncSession) -> None:
    first_run = await _seed_run(service_session, run_number=1)
    second_run = await _seed_run(service_session, run_number=2)
    tracker = FakeTracker()
    source_host = FakeSourceHost()
    first = await execute_governed_ticket_to_pr(
        service_session,
        run=first_run,
        tracker=tracker,
        source_host=source_host,
        repository=_REPO,
    )
    second = await execute_governed_ticket_to_pr(
        service_session,
        run=second_run,
        tracker=tracker,
        source_host=source_host,
        repository=_REPO,
    )
    assert first.deduplicated is False
    assert second.deduplicated is True
    assert second.dedupe_outcome == DEDUPE_OUTCOME_DEDUPLICATED
    assert second.delivery_id == first.delivery_id
    assert second.branch_name == first.branch_name
    assert second.pull_request_url == _PR_URL
    assert second.policy_decision_ids == first.policy_decision_ids
    assert tracker.read_calls == [_TICKET_REF]
    assert tracker.link_calls == [(_TICKET_REF, _PR_URL)]
    assert len(source_host.branch_calls) == 1
    assert len(source_host.pull_request_calls) == 1
    delivery_count = (await service_session.execute(select(func.count()).select_from(TicketToPrDelivery))).scalar_one()
    assert delivery_count == 1
    evidence = await read_ticket_to_pr_evidence(service_session, organisation_id=_ORG, run_id=second_run.id)
    assert set(evidence) == {
        TICKET_LINKAGE_EVIDENCE_KEY,
        PULL_REQUEST_EVIDENCE_KEY,
        DEDUPE_OUTCOME_EVIDENCE_KEY,
    }
    assert evidence[DEDUPE_OUTCOME_EVIDENCE_KEY]["outcome"] == DEDUPE_OUTCOME_DEDUPLICATED
    assert evidence[DEDUPE_OUTCOME_EVIDENCE_KEY]["first_run_id"] == str(first_run.id)
    assert evidence[PULL_REQUEST_EVIDENCE_KEY] == dict(first.pull_request_evidence)


async def test_completed_existing_delivery_without_evidence_records_unavailable_first_run(
    service_session: AsyncSession,
) -> None:
    run = await _seed_run(service_session, run_number=1)
    existing = TicketToPrDelivery(
        organisation_id=_ORG,
        ticket_ref=_TICKET_REF,
        repository=_REPO,
        status=DELIVERY_STATUS_COMPLETED,
        branch_name=_BRANCH,
        pull_request_url=_PR_URL,
        pull_request_number=7,
        first_run_id=None,
        ticket_linkage_evidence={},
        pull_request_evidence={},
        policy_decision_ids=[],
    )
    service_session.add(existing)
    await service_session.flush()
    tracker = FakeTracker()
    source_host = FakeSourceHost()
    outcome = await execute_governed_ticket_to_pr(
        service_session,
        run=run,
        tracker=tracker,
        source_host=source_host,
        repository=_REPO,
    )
    assert outcome.deduplicated is True
    assert not outcome.policy_decision_ids
    assert not tracker.read_calls
    assert not source_host.branch_calls
    dedupe_records = _ticket_ref_evidence(dict(outcome.dedupe_outcome_evidence))
    assert dedupe_records["first_run_id"]["provenance_class"] == "unavailable"
    evidence = await read_ticket_to_pr_evidence(service_session, organisation_id=_ORG, run_id=run.id)
    assert not evidence[TICKET_LINKAGE_EVIDENCE_KEY]
    assert not evidence[PULL_REQUEST_EVIDENCE_KEY]


async def test_incomplete_existing_delivery_refuses_a_duplicate_write(service_session: AsyncSession) -> None:
    run = await _seed_run(service_session)
    service_session.add(
        TicketToPrDelivery(
            organisation_id=_ORG,
            ticket_ref=_TICKET_REF,
            repository=_REPO,
            status=DELIVERY_STATUS_PENDING,
            branch_name=_BRANCH,
            first_run_id=None,
        ),
    )
    await service_session.flush()
    tracker = FakeTracker()
    source_host = FakeSourceHost()
    with pytest.raises(TicketToPrIncompleteDeliveryError) as excinfo:
        await execute_governed_ticket_to_pr(
            service_session,
            run=run,
            tracker=tracker,
            source_host=source_host,
            repository=_REPO,
        )
    assert excinfo.value.error_code == "ticket_to_pr.incomplete_delivery"
    assert not tracker.read_calls
    assert not source_host.branch_calls


async def test_concurrent_claim_conflict_returns_the_competing_delivery(
    service_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = await _seed_run(service_session, run_number=1)
    existing = TicketToPrDelivery(
        organisation_id=_ORG,
        ticket_ref=_TICKET_REF,
        repository=_REPO,
        status=DELIVERY_STATUS_COMPLETED,
        branch_name=_BRANCH,
        pull_request_url=_PR_URL,
        pull_request_number=7,
        first_run_id=run.id,
        ticket_linkage_evidence={"kind": "linear", "ticket_ref": _TICKET_REF, "provenance": []},
        pull_request_evidence={"repository": _REPO, "branch_name": _BRANCH, "provenance": []},
        policy_decision_ids=["decision-1"],
    )
    service_session.add(existing)
    await service_session.flush()

    real_load_delivery = service._load_delivery
    calls: list[int] = []

    async def load_once_hidden(session: AsyncSession, **kwargs: Any) -> TicketToPrDelivery | None:
        calls.append(1)
        if len(calls) == 1:
            return None
        return await real_load_delivery(session, **kwargs)

    monkeypatch.setattr(service, "_load_delivery", load_once_hidden)
    tracker = FakeTracker()
    source_host = FakeSourceHost()
    outcome = await execute_governed_ticket_to_pr(
        service_session,
        run=run,
        tracker=tracker,
        source_host=source_host,
        repository=_REPO,
    )
    assert outcome.deduplicated is True
    assert outcome.delivery_id == existing.id
    assert outcome.policy_decision_ids == ("decision-1",)
    assert not tracker.read_calls
    assert not source_host.branch_calls
    assert len(calls) == 2


async def test_claim_conflict_without_a_visible_delivery_raises_named_error(
    service_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = await _seed_run(service_session, run_number=1)
    existing = TicketToPrDelivery(
        organisation_id=_ORG,
        ticket_ref=_TICKET_REF,
        repository=_REPO,
        status=DELIVERY_STATUS_COMPLETED,
        branch_name=_BRANCH,
        pull_request_url=_PR_URL,
        first_run_id=run.id,
    )
    service_session.add(existing)
    await service_session.flush()

    async def hide_delivery(session: AsyncSession, **kwargs: Any) -> TicketToPrDelivery | None:
        del session, kwargs
        return None

    monkeypatch.setattr(service, "_load_delivery", hide_delivery)
    with pytest.raises(service.TicketToPrError) as excinfo:
        await execute_governed_ticket_to_pr(
            service_session,
            run=run,
            tracker=FakeTracker(),
            source_host=FakeSourceHost(),
            repository=_REPO,
        )
    assert excinfo.value.error_code == "ticket_to_pr.claim_conflict"


async def test_read_ticket_to_pr_evidence_filters_unrelated_run_evidence(service_session: AsyncSession) -> None:
    run = await _seed_run(service_session, run_number=1)
    append_evidence(
        service_session,
        organisation_id=_ORG,
        key="node_other_fact",
        subject_type="run",
        subject_id=str(run.id),
        value={"ignored": True},
        producer_type="run",
    )
    await service_session.flush()
    evidence = await read_ticket_to_pr_evidence(service_session, organisation_id=_ORG, run_id=run.id)
    assert not evidence


async def test_execute_treats_boolean_pull_request_number_as_absent(service_session: AsyncSession) -> None:
    run = await _seed_run(service_session)
    source_host = FakeSourceHost(pull_request={"html_url": _PR_URL, "number": True})
    outcome = await execute_governed_ticket_to_pr(
        service_session,
        run=run,
        tracker=FakeTracker(),
        source_host=source_host,
        repository=_REPO,
    )
    assert outcome.pull_request_number is None


async def test_execute_treats_non_numeric_pull_request_number_as_absent(service_session: AsyncSession) -> None:
    run = await _seed_run(service_session)
    source_host = FakeSourceHost(pull_request={"html_url": _PR_URL, "number": "not-a-number"})
    outcome = await execute_governed_ticket_to_pr(
        service_session,
        run=run,
        tracker=FakeTracker(),
        source_host=source_host,
        repository=_REPO,
    )
    assert outcome.pull_request_number is None
