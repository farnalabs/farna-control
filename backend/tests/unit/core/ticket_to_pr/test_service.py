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
from farna.core.ticket_to_pr.config import (
    DEFAULT_TICKET_TO_PR_BASE_BRANCH,
    parse_ticket_to_pr_trigger_config,
)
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

SessionFactory = async_sessionmaker[AsyncSession]


class FakeTracker:
    """Tracking double for the tracker port protocol."""

    def __init__(
        self,
        *,
        ticket: dict[str, Any] | None = None,
        link: dict[str, Any] | None = None,
        link_error: Exception | None = None,
    ) -> None:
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
        self.link_error = link_error

    async def read_ticket(self, issue_ref: str) -> dict[str, Any]:
        self.read_calls.append(issue_ref)
        return dict(self.ticket)

    async def link_ticket(self, issue_ref: str, pull_request_url: str) -> dict[str, Any]:
        self.link_calls.append((issue_ref, pull_request_url))
        if self.link_error is not None:
            raise self.link_error
        return dict(self.link)


class FakeSourceHost:
    """Tracking double for the source-host port protocol."""

    def __init__(
        self,
        *,
        branch: dict[str, Any] | None = None,
        pull_request: dict[str, Any] | None = None,
        pull_request_error: Exception | None = None,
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
        self.pull_request_error = pull_request_error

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
        if self.pull_request_error is not None:
            raise self.pull_request_error
        return dict(self.pull_request)


@pytest.fixture
async def service_factory() -> AsyncGenerator[SessionFactory, None]:
    engine: AsyncEngine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=_TABLES))
        await conn.exec_driver_sql("PRAGMA foreign_keys = OFF")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    yield maker
    await engine.dispose()


async def _seed_org(factory: SessionFactory, *, org_id: uuid.UUID = _ORG, slug_suffix: str = "one") -> uuid.UUID:
    async with factory() as session, session.begin():
        if await session.get(Organisation, org_id) is None:
            session.add(Organisation(id=org_id, name=f"Ticket To PR Org {slug_suffix}", slug=f"ticket-to-pr-org-{slug_suffix}"))
    return org_id


async def _seed_run(
    factory: SessionFactory,
    *,
    run_number: int = 1,
    work_item_refs: list[Any] | None = None,
    org_id: uuid.UUID = _ORG,
) -> uuid.UUID:
    await _seed_org(factory, org_id=org_id, slug_suffix=org_id.hex[:8])
    refs = [{"kind": "linear", "ref": _TICKET_REF, "source": "derived"}] if work_item_refs is None else work_item_refs
    run_id = uuid.uuid4()
    async with factory() as session, session.begin():
        session.add(
            Run(
                id=run_id,
                organisation_id=org_id,
                pipeline_id=uuid.uuid4(),
                snapshot_id=uuid.uuid4(),
                trigger_type="webhook",
                run_number=run_number,
                input_hash="a" * 64,
                langgraph_thread_id=str(uuid.uuid4()),
                work_item_refs=refs,
            ),
        )
    return run_id


async def _execute(
    factory: SessionFactory,
    run_id: uuid.UUID,
    *,
    tracker: FakeTracker | None = None,
    source_host: FakeSourceHost | None = None,
    repository: str = _REPO,
    policy_gate: TicketToPrPolicyGate | None = None,
    org_id: uuid.UUID = _ORG,
) -> service.TicketToPrOutcome:
    return await execute_governed_ticket_to_pr(
        factory,
        organisation_id=org_id,
        run_id=run_id,
        tracker=tracker if tracker is not None else FakeTracker(),
        source_host=source_host if source_host is not None else FakeSourceHost(),
        repository=repository,
        policy_gate=policy_gate,
    )


async def _count(factory: SessionFactory, model: type[Any]) -> int:
    async with factory() as session:
        return int((await session.execute(select(func.count()).select_from(model))).scalar_one())


async def _deliveries(factory: SessionFactory) -> list[TicketToPrDelivery]:
    async with factory() as session:
        return list((await session.execute(select(TicketToPrDelivery))).scalars().all())


async def _decisions(factory: SessionFactory) -> list[PolicyDecisionRecord]:
    async with factory() as session:
        return list((await session.execute(select(PolicyDecisionRecord))).scalars().all())


async def _evidence_for(factory: SessionFactory, run_id: uuid.UUID, *, org_id: uuid.UUID = _ORG) -> dict[str, Any]:
    async with factory() as session, session.begin():
        return await read_ticket_to_pr_evidence(session, organisation_id=org_id, run_id=run_id)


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


def test_parse_ticket_to_pr_trigger_config_accepts_valid_and_rejects_invalid_blocks() -> None:
    tracker_id = uuid.uuid4()
    source_id = uuid.uuid4()
    config = parse_ticket_to_pr_trigger_config(
        {
            "repository": f"  {_REPO}  ",
            "tracker_connector_instance_id": str(tracker_id),
            "source_host_connector_instance_id": source_id,
        },
    )
    assert config.repository == _REPO
    assert config.base_branch == DEFAULT_TICKET_TO_PR_BASE_BRANCH
    assert config.tracker_connector_instance_id == tracker_id
    assert config.source_host_connector_instance_id == source_id
    with pytest.raises(TicketToPrInputError):
        parse_ticket_to_pr_trigger_config("not-a-mapping")
    with pytest.raises(TicketToPrInputError):
        parse_ticket_to_pr_trigger_config(
            {
                "repository": "",
                "tracker_connector_instance_id": str(tracker_id),
                "source_host_connector_instance_id": str(source_id),
            },
        )
    with pytest.raises(TicketToPrInputError):
        parse_ticket_to_pr_trigger_config(
            {
                "repository": _REPO,
                "base_branch": " ",
                "tracker_connector_instance_id": str(tracker_id),
                "source_host_connector_instance_id": str(source_id),
            },
        )
    with pytest.raises(TicketToPrInputError):
        parse_ticket_to_pr_trigger_config(
            {
                "repository": _REPO,
                "tracker_connector_instance_id": "",
                "source_host_connector_instance_id": str(source_id),
            },
        )
    with pytest.raises(TicketToPrInputError):
        parse_ticket_to_pr_trigger_config(
            {
                "repository": _REPO,
                "tracker_connector_instance_id": "not-a-uuid",
                "source_host_connector_instance_id": str(source_id),
            },
        )


async def test_execute_requires_a_repository_reference(service_factory: SessionFactory) -> None:
    run_id = await _seed_run(service_factory)
    with pytest.raises(TicketToPrInputError) as excinfo:
        await _execute(service_factory, run_id, repository="   ")
    assert excinfo.value.error_code == "ticket_to_pr.repository_required"


async def test_execute_requires_an_existing_run_in_the_organisation(service_factory: SessionFactory) -> None:
    await _seed_org(service_factory)
    with pytest.raises(TicketToPrInputError) as excinfo:
        await _execute(service_factory, uuid.uuid4())
    assert excinfo.value.error_code == "ticket_to_pr.run_not_found"


async def test_execute_requires_a_canonical_work_item_ref(service_factory: SessionFactory) -> None:
    run_id = await _seed_run(
        service_factory,
        work_item_refs=[None, {"kind": "", "ref": ""}],
    )
    with pytest.raises(TicketToPrInputError) as excinfo:
        await _execute(service_factory, run_id)
    assert excinfo.value.error_code == "ticket_to_pr.ticket_ref_missing"

    async with service_factory() as session, session.begin():
        run = await session.get(Run, run_id)
        assert run is not None
        run.work_item_refs = None
    with pytest.raises(TicketToPrInputError) as null_refs_exc:
        await _execute(service_factory, run_id)
    assert null_refs_exc.value.error_code == "ticket_to_pr.ticket_ref_missing"


async def test_execute_skips_malformed_work_item_refs_and_uses_the_canonical_pair(service_factory: SessionFactory) -> None:
    run_id = await _seed_run(
        service_factory,
        work_item_refs=[None, {"kind": "", "ref": ""}, {"kind": "linear", "ref": "far 3388"}],
    )
    tracker = FakeTracker()
    outcome = await _execute(service_factory, run_id, tracker=tracker)
    assert outcome.ticket_ref == _TICKET_REF
    assert tracker.read_calls == [_TICKET_REF]


async def test_execute_records_linkage_pr_evidence_and_policy_decisions(service_factory: SessionFactory) -> None:
    run_id = await _seed_run(service_factory)
    tracker = FakeTracker()
    source_host = FakeSourceHost()
    outcome = await _execute(
        service_factory,
        run_id,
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

    deliveries = await _deliveries(service_factory)
    assert len(deliveries) == 1
    delivery = deliveries[0]
    assert delivery.status == DELIVERY_STATUS_COMPLETED
    assert delivery.ticket_ref == _TICKET_REF
    assert delivery.repository == _REPO
    assert delivery.branch_name == _BRANCH
    assert delivery.pull_request_url == _PR_URL
    assert delivery.pull_request_number == 7
    assert delivery.first_run_id == run_id
    assert delivery.policy_decision_ids == list(outcome.policy_decision_ids)
    assert delivery.completed_at is not None
    assert delivery.ticket_linkage_evidence == dict(outcome.ticket_linkage_evidence)
    assert delivery.pull_request_evidence == dict(outcome.pull_request_evidence)

    decisions = await _decisions(service_factory)
    assert len(decisions) == len(TICKET_TO_PR_WRITE_ACTIONS)
    assert {row.action for row in decisions} == set(TICKET_TO_PR_WRITE_ACTIONS)
    assert all(row.outcome == "allow" for row in decisions)
    assert all(row.subject == f"run:{run_id}" for row in decisions)

    evidence = await _evidence_for(service_factory, run_id)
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
    assert evidence[DEDUPE_OUTCOME_EVIDENCE_KEY]["first_run_id"] == str(run_id)


async def test_execute_records_unavailable_fields_when_responses_omit_them(service_factory: SessionFactory) -> None:
    run_id = await _seed_run(service_factory)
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
    outcome = await _execute(service_factory, run_id, tracker=tracker, source_host=source_host)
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


async def test_execute_refuses_write_without_an_allowing_policy_decision(service_factory: SessionFactory) -> None:
    run_id = await _seed_run(service_factory)
    tracker = FakeTracker()
    source_host = FakeSourceHost()
    denying_gate = TicketToPrPolicyGate(author_policy_bundle(bundle_id="no-write-rules", version="1", rules=()))
    with pytest.raises(PolicyWriteRefusedError) as excinfo:
        await _execute(service_factory, run_id, tracker=tracker, source_host=source_host, policy_gate=denying_gate)
    assert excinfo.value.action == TICKET_TO_PR_BRANCH_CREATE_ACTION
    assert excinfo.value.reason == "no_matching_policy_rule"
    assert not tracker.read_calls
    assert not tracker.link_calls
    assert not source_host.branch_calls
    assert not source_host.pull_request_calls
    assert await _count(service_factory, TicketToPrDelivery) == 0
    decisions = await _decisions(service_factory)
    assert len(decisions) == 1
    assert decisions[0].outcome == "deny"


async def test_execute_refuses_a_partial_policy_bundle_before_any_external_write(service_factory: SessionFactory) -> None:
    run_id = await _seed_run(service_factory)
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
        await _execute(
            service_factory,
            run_id,
            tracker=tracker,
            source_host=source_host,
            policy_gate=TicketToPrPolicyGate(partial_bundle),
        )
    assert excinfo.value.action == TICKET_TO_PR_WRITE_ACTIONS[1]
    assert not tracker.read_calls
    assert not source_host.branch_calls
    assert not source_host.pull_request_calls
    assert await _count(service_factory, TicketToPrDelivery) == 0


async def test_execute_refuses_when_pull_request_response_omits_the_url(service_factory: SessionFactory) -> None:
    run_id = await _seed_run(service_factory)
    tracker = FakeTracker()
    source_host = FakeSourceHost(pull_request={"number": 7})
    with pytest.raises(TicketToPrEvidenceError) as excinfo:
        await _execute(service_factory, run_id, tracker=tracker, source_host=source_host)
    assert excinfo.value.error_code == "ticket_to_pr.pull_request_url_missing"
    assert len(source_host.branch_calls) == 1
    assert not tracker.link_calls
    deliveries = await _deliveries(service_factory)
    assert len(deliveries) == 1
    assert deliveries[0].status == DELIVERY_STATUS_PENDING
    assert deliveries[0].branch_created is True


async def test_repeated_execution_deduplicates_to_one_delivery_and_records_outcome(service_factory: SessionFactory) -> None:
    first_run_id = await _seed_run(service_factory, run_number=1)
    second_run_id = await _seed_run(service_factory, run_number=2)
    tracker = FakeTracker()
    source_host = FakeSourceHost()
    first = await _execute(service_factory, first_run_id, tracker=tracker, source_host=source_host)
    second = await _execute(service_factory, second_run_id, tracker=tracker, source_host=source_host)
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
    assert await _count(service_factory, TicketToPrDelivery) == 1
    evidence = await _evidence_for(service_factory, second_run_id)
    assert set(evidence) == {
        TICKET_LINKAGE_EVIDENCE_KEY,
        PULL_REQUEST_EVIDENCE_KEY,
        DEDUPE_OUTCOME_EVIDENCE_KEY,
    }
    assert evidence[DEDUPE_OUTCOME_EVIDENCE_KEY]["outcome"] == DEDUPE_OUTCOME_DEDUPLICATED
    assert evidence[DEDUPE_OUTCOME_EVIDENCE_KEY]["first_run_id"] == str(first_run_id)
    assert evidence[PULL_REQUEST_EVIDENCE_KEY] == dict(first.pull_request_evidence)


async def test_completed_existing_delivery_without_evidence_records_unavailable_first_run(
    service_factory: SessionFactory,
) -> None:
    run_id = await _seed_run(service_factory, run_number=1)
    async with service_factory() as session, session.begin():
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
        existing.ticket_linkage_evidence = {"kind": "linear", "ticket_ref": _TICKET_REF, "provenance": []}
        existing.pull_request_evidence = {"repository": _REPO, "branch_name": _BRANCH, "provenance": []}
        session.add(existing)
        await session.flush()
    tracker = FakeTracker()
    source_host = FakeSourceHost()
    outcome = await _execute(service_factory, run_id, tracker=tracker, source_host=source_host)
    assert outcome.deduplicated is True
    assert not outcome.policy_decision_ids
    assert not tracker.read_calls
    assert not source_host.branch_calls
    dedupe_records = _ticket_ref_evidence(dict(outcome.dedupe_outcome_evidence))
    assert dedupe_records["first_run_id"]["provenance_class"] == "unavailable"
    evidence = await _evidence_for(service_factory, run_id)
    assert evidence[TICKET_LINKAGE_EVIDENCE_KEY]["ticket_ref"] == _TICKET_REF
    assert evidence[PULL_REQUEST_EVIDENCE_KEY]["repository"] == _REPO


async def test_completed_existing_delivery_with_empty_evidence_returns_empty_evidence(
    service_factory: SessionFactory,
) -> None:
    run_id = await _seed_run(service_factory, run_number=1)
    async with service_factory() as session, session.begin():
        session.add(
            TicketToPrDelivery(
                organisation_id=_ORG,
                ticket_ref=_TICKET_REF,
                repository=_REPO,
                status=DELIVERY_STATUS_COMPLETED,
                branch_name=_BRANCH,
                pull_request_url=_PR_URL,
                first_run_id=run_id,
                ticket_linkage_evidence={},
                pull_request_evidence={},
            ),
        )
    outcome = await _execute(service_factory, run_id)
    assert outcome.deduplicated is True
    evidence = await _evidence_for(service_factory, run_id)
    assert not evidence[TICKET_LINKAGE_EVIDENCE_KEY]
    assert not evidence[PULL_REQUEST_EVIDENCE_KEY]


async def test_pending_existing_delivery_without_branch_records_pending_outcome(service_factory: SessionFactory) -> None:
    run_id = await _seed_run(service_factory)
    async with service_factory() as session, session.begin():
        session.add(
            TicketToPrDelivery(
                organisation_id=_ORG,
                ticket_ref=_TICKET_REF,
                repository=_REPO,
                status=DELIVERY_STATUS_PENDING,
                branch_name=_BRANCH,
                first_run_id=run_id,
            ),
        )
    tracker = FakeTracker()
    source_host = FakeSourceHost()
    outcome = await _execute(
        service_factory,
        run_id,
        tracker=tracker,
        source_host=source_host,
        policy_gate=TicketToPrPolicyGate.default(),
    )
    assert outcome.deduplicated is True
    assert outcome.dedupe_outcome == "pending"
    assert not tracker.read_calls
    assert not source_host.branch_calls
    evidence = await _evidence_for(service_factory, run_id)
    assert evidence[DEDUPE_OUTCOME_EVIDENCE_KEY]["outcome"] == "pending"


async def test_concurrent_claim_conflict_returns_the_competing_delivery(
    service_factory: SessionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_id = await _seed_run(service_factory, run_number=1)
    async with service_factory() as session, session.begin():
        session.add(
            TicketToPrDelivery(
                organisation_id=_ORG,
                ticket_ref=_TICKET_REF,
                repository=_REPO,
                status=DELIVERY_STATUS_COMPLETED,
                branch_name=_BRANCH,
                pull_request_url=_PR_URL,
                pull_request_number=7,
                first_run_id=run_id,
                ticket_linkage_evidence={"kind": "linear", "ticket_ref": _TICKET_REF, "provenance": []},
                pull_request_evidence={"repository": _REPO, "branch_name": _BRANCH, "provenance": []},
                policy_decision_ids=["decision-1"],
            ),
        )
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
    outcome = await _execute(service_factory, run_id, tracker=tracker, source_host=source_host)
    assert outcome.deduplicated is True
    assert outcome.policy_decision_ids == ("decision-1",)
    assert not tracker.read_calls
    assert not source_host.branch_calls
    assert len(calls) == 2


async def test_claim_conflict_without_a_visible_delivery_raises_named_error(
    service_factory: SessionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_id = await _seed_run(service_factory, run_number=1)
    async with service_factory() as session, session.begin():
        session.add(
            TicketToPrDelivery(
                organisation_id=_ORG,
                ticket_ref=_TICKET_REF,
                repository=_REPO,
                status=DELIVERY_STATUS_COMPLETED,
                branch_name=_BRANCH,
                pull_request_url=_PR_URL,
                first_run_id=run_id,
            ),
        )

    async def hide_delivery(session: AsyncSession, **kwargs: Any) -> TicketToPrDelivery | None:
        del session, kwargs
        return None

    monkeypatch.setattr(service, "_load_delivery", hide_delivery)
    with pytest.raises(service.TicketToPrError) as excinfo:
        await _execute(service_factory, run_id)
    assert excinfo.value.error_code == "ticket_to_pr.claim_conflict"


async def test_resume_pending_delivery_creates_only_the_missing_pull_request_and_link(
    service_factory: SessionFactory,
) -> None:
    run_id = await _seed_run(service_factory)
    tracker = FakeTracker()
    failing_source = FakeSourceHost(branch={}, pull_request_error=RuntimeError("transient pull request failure"))
    with pytest.raises(RuntimeError):
        await _execute(service_factory, run_id, tracker=tracker, source_host=failing_source)
    pending = await _deliveries(service_factory)
    assert len(pending) == 1
    assert pending[0].status == DELIVERY_STATUS_PENDING
    assert pending[0].branch_created is True
    assert len(pending[0].policy_decision_ids) == len(TICKET_TO_PR_WRITE_ACTIONS)

    source_host = FakeSourceHost()
    outcome = await _execute(
        service_factory,
        run_id,
        tracker=tracker,
        source_host=source_host,
        policy_gate=TicketToPrPolicyGate.default(),
    )
    assert outcome.deduplicated is False
    assert outcome.branch_ref is None
    assert outcome.pull_request_url == _PR_URL
    assert outcome.policy_decision_ids == tuple(pending[0].policy_decision_ids)
    assert len(failing_source.branch_calls) == 1
    assert not source_host.branch_calls
    assert len(source_host.pull_request_calls) == 1
    assert tracker.link_calls == [(_TICKET_REF, _PR_URL)]
    deliveries = await _deliveries(service_factory)
    assert deliveries[0].status == DELIVERY_STATUS_COMPLETED
    assert deliveries[0].pull_request_url == _PR_URL
    assert deliveries[0].ticket_linked is True


async def test_resume_pending_delivery_with_pull_request_created_only_links_and_finalises(
    service_factory: SessionFactory,
) -> None:
    run_id = await _seed_run(service_factory)
    failing_tracker = FakeTracker(link_error=RuntimeError("transient link failure"))
    source_host = FakeSourceHost()
    with pytest.raises(RuntimeError):
        await _execute(
            service_factory,
            run_id,
            tracker=failing_tracker,
            source_host=source_host,
        )
    pending = await _deliveries(service_factory)
    assert len(pending) == 1
    assert pending[0].status == DELIVERY_STATUS_PENDING
    assert pending[0].branch_created is True
    assert pending[0].pull_request_url == _PR_URL
    assert pending[0].ticket_linked is False
    assert len(pending[0].policy_decision_ids) == len(TICKET_TO_PR_WRITE_ACTIONS)

    tracker = FakeTracker()
    resumed_source = FakeSourceHost()
    outcome = await _execute(
        service_factory,
        run_id,
        tracker=tracker,
        source_host=resumed_source,
        policy_gate=TicketToPrPolicyGate.default(),
    )
    assert outcome.deduplicated is False
    assert outcome.branch_ref == f"refs/heads/{_BRANCH}"
    assert outcome.pull_request_url == _PR_URL
    assert outcome.policy_decision_ids == tuple(pending[0].policy_decision_ids)
    assert tracker.read_calls == [_TICKET_REF]
    assert tracker.link_calls == [(_TICKET_REF, _PR_URL)]
    assert not resumed_source.branch_calls
    assert not resumed_source.pull_request_calls
    deliveries = await _deliveries(service_factory)
    assert deliveries[0].status == DELIVERY_STATUS_COMPLETED
    assert deliveries[0].ticket_linked is True


async def test_resume_pending_delivery_with_link_recorded_only_finalises(
    service_factory: SessionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_id = await _seed_run(service_factory)
    real_finalise = service._finalise_delivery
    fail_once = {"failed": False}

    async def finalise_once_failing(*args: Any, **kwargs: Any) -> None:
        if not fail_once["failed"]:
            fail_once["failed"] = True
            raise RuntimeError("transient finalise failure")
        await real_finalise(*args, **kwargs)

    monkeypatch.setattr(service, "_finalise_delivery", finalise_once_failing)
    with pytest.raises(RuntimeError):
        await _execute(service_factory, run_id)
    pending = await _deliveries(service_factory)
    assert len(pending) == 1
    assert pending[0].status == DELIVERY_STATUS_PENDING
    assert pending[0].ticket_linked is True
    assert len(pending[0].policy_decision_ids) == len(TICKET_TO_PR_WRITE_ACTIONS)

    tracker = FakeTracker()
    source_host = FakeSourceHost()
    outcome = await _execute(
        service_factory,
        run_id,
        tracker=tracker,
        source_host=source_host,
        policy_gate=TicketToPrPolicyGate.default(),
    )
    assert outcome.deduplicated is False
    assert outcome.branch_ref == f"refs/heads/{_BRANCH}"
    assert outcome.pull_request_url == _PR_URL
    assert outcome.policy_decision_ids == tuple(pending[0].policy_decision_ids)
    assert not tracker.read_calls
    assert not tracker.link_calls
    assert not source_host.branch_calls
    assert not source_host.pull_request_calls
    deliveries = await _deliveries(service_factory)
    assert deliveries[0].status == DELIVERY_STATUS_COMPLETED


async def test_pending_delivery_without_recorded_policy_decisions_does_not_resume_writes(
    service_factory: SessionFactory,
) -> None:
    run_id = await _seed_run(service_factory)
    async with service_factory() as session, session.begin():
        session.add(
            TicketToPrDelivery(
                organisation_id=_ORG,
                ticket_ref=_TICKET_REF,
                repository=_REPO,
                status=DELIVERY_STATUS_PENDING,
                branch_name=_BRANCH,
                branch_created=True,
                branch_ref=f"refs/heads/{_BRANCH}",
                first_run_id=run_id,
                policy_decision_ids=[],
            ),
        )
    tracker = FakeTracker()
    source_host = FakeSourceHost()
    outcome = await _execute(
        service_factory,
        run_id,
        tracker=tracker,
        source_host=source_host,
        policy_gate=TicketToPrPolicyGate.default(),
    )
    assert outcome.deduplicated is True
    assert outcome.dedupe_outcome == "pending"
    assert not tracker.read_calls
    assert not source_host.branch_calls
    assert not source_host.pull_request_calls


async def test_finalise_delivery_refuses_missing_mismatched_and_non_pending_rows(
    service_factory: SessionFactory,
) -> None:
    run_id = await _seed_run(service_factory)
    with pytest.raises(service.TicketToPrError) as missing:
        await service._finalise_delivery(
            service_factory,
            organisation_id=_ORG,
            run_id=run_id,
            delivery_id=uuid.uuid4(),
            ticket_linkage={},
            pull_request_evidence={},
            dedupe={},
            pull_request_url=_PR_URL,
            pull_request_number=7,
            decision_ids=(),
        )
    assert missing.value.error_code == "ticket_to_pr.delivery_not_found"

    other_org = uuid.uuid4()
    await _seed_org(service_factory, org_id=other_org, slug_suffix="other")
    async with service_factory() as session, session.begin():
        foreign = TicketToPrDelivery(
            organisation_id=other_org,
            ticket_ref=_TICKET_REF,
            repository=_REPO,
            status=DELIVERY_STATUS_COMPLETED,
            branch_name=_BRANCH,
            first_run_id=run_id,
        )
        session.add(foreign)
        await session.flush()
        foreign_id = foreign.id
    with pytest.raises(service.TicketToPrError) as mismatched:
        await service._finalise_delivery(
            service_factory,
            organisation_id=_ORG,
            run_id=run_id,
            delivery_id=foreign_id,
            ticket_linkage={},
            pull_request_evidence={},
            dedupe={},
            pull_request_url=_PR_URL,
            pull_request_number=7,
            decision_ids=(),
        )
    assert mismatched.value.error_code == "ticket_to_pr.delivery_not_found"

    async with service_factory() as session, session.begin():
        same_org = TicketToPrDelivery(
            organisation_id=_ORG,
            ticket_ref=_TICKET_REF,
            repository="acme/other",
            status=DELIVERY_STATUS_COMPLETED,
            branch_name=_BRANCH,
            first_run_id=run_id,
        )
        session.add(same_org)
        await session.flush()
        same_org_id = same_org.id
    with pytest.raises(TicketToPrIncompleteDeliveryError):
        await service._finalise_delivery(
            service_factory,
            organisation_id=_ORG,
            run_id=run_id,
            delivery_id=same_org_id,
            ticket_linkage={},
            pull_request_evidence={},
            dedupe={},
            pull_request_url=_PR_URL,
            pull_request_number=7,
            decision_ids=(),
        )


async def test_execute_treats_boolean_pull_request_number_as_absent(service_factory: SessionFactory) -> None:
    run_id = await _seed_run(service_factory)
    source_host = FakeSourceHost(pull_request={"html_url": _PR_URL, "number": True})
    outcome = await _execute(service_factory, run_id, source_host=source_host)
    assert outcome.pull_request_number is None


async def test_execute_treats_non_numeric_pull_request_number_as_absent(service_factory: SessionFactory) -> None:
    run_id = await _seed_run(service_factory)
    source_host = FakeSourceHost(pull_request={"html_url": _PR_URL, "number": "not-a-number"})
    outcome = await _execute(service_factory, run_id, source_host=source_host)
    assert outcome.pull_request_number is None


async def test_execute_fails_closed_when_claim_produces_no_state(
    service_factory: SessionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_id = await _seed_run(service_factory)

    async def no_state(*args: Any, **kwargs: Any) -> tuple[Any, Any, Any]:
        del args, kwargs
        return None, None, None

    monkeypatch.setattr(service, "_claim_or_dedupe", no_state)
    with pytest.raises(service.TicketToPrError) as excinfo:
        await _execute(service_factory, run_id)
    assert excinfo.value.error_code == "ticket_to_pr.claim_state_missing"


async def test_read_ticket_to_pr_evidence_filters_unrelated_run_evidence(service_factory: SessionFactory) -> None:
    run_id = await _seed_run(service_factory, run_number=1)
    async with service_factory() as session, session.begin():
        append_evidence(
            session,
            organisation_id=_ORG,
            key="node_other_fact",
            subject_type="run",
            subject_id=str(run_id),
            value={"ignored": True},
            producer_type="run",
        )
    evidence = await _evidence_for(service_factory, run_id)
    assert not evidence
