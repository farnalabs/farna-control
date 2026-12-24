"""Unit tests: collecting the product records a release manifest covers (FAR-2936).

Runs against real SQLite with the relevant tables created from the ORM metadata,
so the queries and serialisation are exercised without Docker. The Docker
end-to-end proof lives in the integration suite.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine

import farna.db.models  # noqa: F401  (registers every mapper on Base.metadata)
from farna.core.evidence_pack.manifest import sha256_hex
from farna.core.evidence_pack.run_record import encode_run_record
from farna.core.release_evidence.collect import collect_release_records
from farna.core.run_field_provenance import serialize_run_agent_provenance
from farna.db.models.account import Account
from farna.db.models.base import Base
from farna.db.models.check import Check
from farna.db.models.check_result import CheckResult
from farna.db.models.collection_install import CollectionInstall
from farna.db.models.licence_gate import LicenceGateWaiver
from farna.db.models.organisation import Organisation
from farna.db.models.pipeline import Pipeline
from farna.db.models.pipeline_snapshot import PipelineSnapshot
from farna.db.models.run import Run

pytestmark = pytest.mark.asyncio

_ORG_ID = uuid.UUID("aaaaaaaa-0000-0000-0000-000000000001")
_OTHER_ORG_ID = uuid.UUID("aaaaaaaa-0000-0000-0000-000000000002")
_ACCOUNT_ID = uuid.UUID("bbbbbbbb-0000-0000-0000-000000000001")
_PIPELINE_ID = uuid.UUID("cccccccc-0000-0000-0000-000000000001")
_SNAPSHOT_ID = uuid.UUID("cccccccc-0000-0000-0000-000000000002")
_RUN_1 = uuid.UUID("dddddddd-0000-0000-0000-000000000001")
_RUN_2 = uuid.UUID("dddddddd-0000-0000-0000-000000000002")
_RUN_3 = uuid.UUID("dddddddd-0000-0000-0000-000000000003")
_RUN_OTHER_ORG = uuid.UUID("dddddddd-0000-0000-0000-000000000009")
_CHECK_1 = uuid.UUID("eeeeeeee-0000-0000-0000-000000000001")
_CHECK_2 = uuid.UUID("eeeeeeee-0000-0000-0000-000000000002")
_INSTALL_ID = uuid.UUID("ffffffff-0000-0000-0000-000000000001")
_NOW = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)

_TABLES = [
    Organisation.__table__,
    Account.__table__,
    Pipeline.__table__,
    PipelineSnapshot.__table__,
    Run.__table__,
    Check.__table__,
    CheckResult.__table__,
    CollectionInstall.__table__,
    LicenceGateWaiver.__table__,
]


@pytest_asyncio.fixture
async def engine(tmp_path) -> AsyncIterator[AsyncEngine]:
    url = f"sqlite+aiosqlite:///{tmp_path / 'release_evidence.db'}"
    created = create_async_engine(url)
    async with created.begin() as conn:
        await conn.run_sync(lambda connection: Base.metadata.create_all(connection, tables=_TABLES))
    try:
        yield created
    finally:
        await created.dispose()


def _run(*, run_id: uuid.UUID, org_id: uuid.UUID, number: int, refs: list[dict[str, str]] | None, coverage: list[dict[str, str]] | None, status: str = "complete") -> Run:
    return Run(
        id=run_id,
        organisation_id=org_id,
        pipeline_id=_PIPELINE_ID,
        snapshot_id=_SNAPSHOT_ID,
        trigger_type="manual",
        status=status,
        run_number=number,
        input_hash="a" * 64,
        langgraph_thread_id=str(uuid.uuid4()),
        created_at=_NOW,
        work_item_refs=refs,
        seam_coverage_json=coverage,
    )


_ENFORCED = {"seam": "ingestion_edge", "state": "enforced", "provenance": "attested", "reason": "1 ingestion-edge guardrail evaluated"}
_DEGRADED = {"seam": "node_output_edge", "state": "degraded", "provenance": "derived", "reason": "1 node-output guardrail bound but none evaluated"}
_NOT_APPLICABLE = {"seam": "runtime_loop", "state": "not_applicable", "provenance": "derived", "reason": "runtime does not expose a tool-event contract"}


async def _seed(engine: AsyncEngine) -> None:
    async with AsyncSession(engine, expire_on_commit=False) as session, session.begin():
        session.add(Organisation(id=_ORG_ID, name="Release Org", slug="release-org"))
        session.add(Organisation(id=_OTHER_ORG_ID, name="Other Org", slug="other-org"))
        session.add(Account(id=_ACCOUNT_ID, email="dev@example.com", display_name="Dev", kind="human", auth_provider="local", active=True))
        session.add(Pipeline(id=_PIPELINE_ID, organisation_id=_ORG_ID, name="Release Pipeline", account_id=_ACCOUNT_ID))
        await session.flush()
        session.add(
            PipelineSnapshot(
                id=_SNAPSHOT_ID,
                organisation_id=_ORG_ID,
                pipeline_id=_PIPELINE_ID,
                snapshot_version=1,
                graph_json={"nodes": []},
                connector_bindings_json=[],
                schema_pins_json=[],
                prompt_pins_json=[],
                model_backend_pins_json=[],
                config_json={},
                run_context_defaults={},
            )
        )
        session.add_all(
            [
                _run(run_id=_RUN_1, org_id=_ORG_ID, number=1, refs=[{"kind": "linear", "ref": "FAR-101"}], coverage=[_ENFORCED, _DEGRADED, _NOT_APPLICABLE]),
                _run(run_id=_RUN_2, org_id=_ORG_ID, number=2, refs=[{"kind": "linear", "ref": "FAR-999"}], coverage=[_ENFORCED, _ENFORCED, _NOT_APPLICABLE], status="failed"),
                _run(run_id=_RUN_3, org_id=_ORG_ID, number=3, refs=[{"kind": "linear", "ref": "FAR-102"}], coverage=None),
                _run(run_id=_RUN_OTHER_ORG, org_id=_OTHER_ORG_ID, number=1, refs=[{"kind": "linear", "ref": "FAR-101"}], coverage=[_ENFORCED, _DEGRADED, _NOT_APPLICABLE]),
            ]
        )
        session.add_all(
            [
                Check(id=_CHECK_1, organisation_id=_ORG_ID, pipeline_id=_PIPELINE_ID, account_id=_ACCOUNT_ID, check_type="regex", config_json={}, version=1),
                Check(id=_CHECK_2, organisation_id=_ORG_ID, pipeline_id=_PIPELINE_ID, account_id=_ACCOUNT_ID, check_type="model_judge", config_json={}, version=1),
                CheckResult(id=uuid.uuid4(), organisation_id=_ORG_ID, run_id=_RUN_1, check_id=_CHECK_1, passed=True, outcome="pass", score=1.0),
                CheckResult(id=uuid.uuid4(), organisation_id=_ORG_ID, run_id=_RUN_3, check_id=_CHECK_2, passed=False, outcome="fail", score=0.1),
            ]
        )
        session.add(
            CollectionInstall(
                install_id=_INSTALL_ID,
                collection_id=uuid.uuid4(),
                collection_version="1.0",
                organisation_id=_ORG_ID,
                status="installed",
                created_by=_ACCOUNT_ID,
            )
        )
        await session.flush()
        session.add_all(
            [
                LicenceGateWaiver(
                    id=uuid.uuid4(),
                    baseline_id=None,
                    collection_install_id=_INSTALL_ID,
                    kind="waiver",
                    finding_key="pkg:AGPL-3.0",
                    package_name="pkg",
                    licence="AGPL-3.0",
                    severity="high",
                    rule="copyleft",
                    owner_account_id=_ACCOUNT_ID,
                    owner_identity="dev@example.com",
                    reason="reviewed",
                    expires_at=_NOW + timedelta(days=30),
                ),
                LicenceGateWaiver(
                    id=uuid.uuid4(),
                    baseline_id=None,
                    collection_install_id=_INSTALL_ID,
                    kind="waiver",
                    finding_key="old:GPL-2.0",
                    package_name="old",
                    licence="GPL-2.0",
                    severity="low",
                    rule="copyleft",
                    owner_account_id=_ACCOUNT_ID,
                    owner_identity="dev@example.com",
                    reason="legacy",
                    expires_at=_NOW - timedelta(days=1),
                ),
            ]
        )


class TestSelectRuns:
    async def test_selects_only_runs_that_served_a_range_ticket(self, engine: AsyncEngine) -> None:
        await _seed(engine)
        async with AsyncSession(engine, expire_on_commit=False) as session:
            records = await collect_release_records(session, org_id=_ORG_ID, tickets=["FAR-101", "FAR-102"], now=_NOW)

        assert [run.run_id for run in records.runs] == [str(_RUN_1), str(_RUN_3)]
        assert records.matched_tickets == ("FAR-101", "FAR-102")
        assert not records.unmatched_tickets

    async def test_another_orgs_run_is_never_selected(self, engine: AsyncEngine) -> None:
        await _seed(engine)
        async with AsyncSession(engine, expire_on_commit=False) as session:
            records = await collect_release_records(session, org_id=_ORG_ID, tickets=["FAR-101"], now=_NOW)

        assert str(_RUN_OTHER_ORG) not in {run.run_id for run in records.runs}

    async def test_explicit_run_ids_override_ref_selection(self, engine: AsyncEngine) -> None:
        await _seed(engine)
        async with AsyncSession(engine, expire_on_commit=False) as session:
            records = await collect_release_records(session, org_id=_ORG_ID, tickets=["FAR-101", "FAR-102"], explicit_run_ids=[_RUN_2], now=_NOW)

        assert [run.run_id for run in records.runs] == [str(_RUN_2)]
        assert not records.matched_tickets
        assert not records.unmatched_tickets
        assert any(gap.signal == "run_id_override" for gap in records.gaps)
        assert not any(gap.signal == "unlinked_tickets" for gap in records.gaps)

    async def test_an_unmatched_ticket_is_recorded_as_a_gap(self, engine: AsyncEngine) -> None:
        await _seed(engine)
        async with AsyncSession(engine, expire_on_commit=False) as session:
            records = await collect_release_records(session, org_id=_ORG_ID, tickets=["FAR-500"], now=_NOW)

        assert records.unmatched_tickets == ("FAR-500",)
        assert any(gap.signal == "unlinked_tickets" for gap in records.gaps)
        assert any(gap.signal == "release_runs" for gap in records.gaps)

    async def test_explicit_override_replaces_the_unlinked_ticket_gap(self, engine: AsyncEngine) -> None:
        await _seed(engine)
        async with AsyncSession(engine, expire_on_commit=False) as session:
            normal = await collect_release_records(session, org_id=_ORG_ID, tickets=["FAR-500"], now=_NOW)
            explicit = await collect_release_records(session, org_id=_ORG_ID, tickets=["FAR-500"], explicit_run_ids=[_RUN_2], now=_NOW)

        assert any(gap.signal == "unlinked_tickets" for gap in normal.gaps)
        assert not any(gap.signal == "unlinked_tickets" for gap in explicit.gaps)
        assert any(gap.signal == "run_id_override" for gap in explicit.gaps)
        assert not explicit.unmatched_tickets


class TestCheckOutcomes:
    async def test_check_outcomes_carry_type_and_outcome(self, engine: AsyncEngine) -> None:
        await _seed(engine)
        async with AsyncSession(engine, expire_on_commit=False) as session:
            records = await collect_release_records(session, org_id=_ORG_ID, tickets=["FAR-101", "FAR-102"], now=_NOW)

        outcomes = {(outcome.run_id, outcome.check_id): outcome for outcome in records.check_outcomes}
        passed = outcomes[(str(_RUN_1), str(_CHECK_1))]
        failed = outcomes[(str(_RUN_3), str(_CHECK_2))]
        assert passed.outcome == "pass"
        assert passed.check_type == "regex"
        assert failed.outcome == "fail"
        assert failed.check_type == "model_judge"

    async def test_no_runs_yields_no_check_outcomes(self, engine: AsyncEngine) -> None:
        await _seed(engine)
        async with AsyncSession(engine, expire_on_commit=False) as session:
            records = await collect_release_records(session, org_id=_ORG_ID, tickets=["FAR-none"], now=_NOW)

        assert not records.check_outcomes


class TestSkippedChecks:
    async def test_every_non_enforced_seam_becomes_a_skipped_check(self, engine: AsyncEngine) -> None:
        await _seed(engine)
        async with AsyncSession(engine, expire_on_commit=False) as session:
            records = await collect_release_records(session, org_id=_ORG_ID, tickets=["FAR-101"], now=_NOW)

        names = {(check.name, check.state) for check in records.skipped_checks}
        assert names == {("node_output_edge", "degraded"), ("runtime_loop", "not_applicable")}
        assert all(check.run_id == str(_RUN_1) for check in records.skipped_checks)

    async def test_a_run_without_seam_coverage_is_an_honest_gap(self, engine: AsyncEngine) -> None:
        await _seed(engine)
        async with AsyncSession(engine, expire_on_commit=False) as session:
            records = await collect_release_records(session, org_id=_ORG_ID, tickets=["FAR-102"], now=_NOW)

        assert any(gap.signal == "seam_coverage" and str(_RUN_3) in gap.detail for gap in records.gaps)

    async def test_the_known_unrecorded_signals_are_named_as_gaps(self, engine: AsyncEngine) -> None:
        await _seed(engine)
        async with AsyncSession(engine, expire_on_commit=False) as session:
            records = await collect_release_records(session, org_id=_ORG_ID, tickets=["FAR-101"], now=_NOW)

        signals = {gap.signal for gap in records.gaps}
        assert "check_coverage" in signals
        assert "ci_checks" in signals


class TestWaivers:
    async def test_waivers_carry_owner_expiry_and_expired_flag(self, engine: AsyncEngine) -> None:
        await _seed(engine)
        async with AsyncSession(engine, expire_on_commit=False) as session:
            records = await collect_release_records(session, org_id=_ORG_ID, tickets=["FAR-101"], now=_NOW)

        waivers = {waiver.finding_key: waiver for waiver in records.waivers}
        current = waivers["pkg:AGPL-3.0"]
        expired = waivers["old:GPL-2.0"]
        assert current.owner_identity == "dev@example.com"
        assert current.expired is False
        assert expired.expired is True

    async def test_no_collection_install_yields_no_waivers(self, engine: AsyncEngine) -> None:
        async with AsyncSession(engine, expire_on_commit=False) as session, session.begin():
            session.add(Organisation(id=_ORG_ID, name="Empty Org", slug="empty-org"))
        async with AsyncSession(engine, expire_on_commit=False) as session:
            records = await collect_release_records(session, org_id=_ORG_ID, tickets=[], now=_NOW)

        assert not records.waivers


class TestPinnedRunRecordDigest:
    async def test_record_sha256_matches_the_signed_pack_record_with_agent_pins(self, engine: AsyncEngine) -> None:
        await _seed(engine)
        node_id = "11111111-1111-4111-8111-111111111111"
        async with AsyncSession(engine, expire_on_commit=False) as session, session.begin():
            snapshot = await session.get(PipelineSnapshot, _SNAPSHOT_ID)
            assert snapshot is not None
            snapshot.agent_pins_json = {
                "schemaVersion": 1,
                "nodes": {
                    node_id: {
                        "node_id": node_id,
                        "agent_id": "22222222-2222-4222-8222-222222222222",
                        "agent_name": "PR Reviewer",
                        "agent_version_id": "33333333-3333-4333-8333-333333333333",
                        "agent_version_no": 3,
                        "kind": "harness",
                        "harness": "opencodev1",
                        "model_class": "builder",
                        "resolved_digest": "a" * 64,
                        "bundle_digest": "b" * 64,
                        "capabilities": [],
                        "snippets": [],
                        "files": [],
                        "mcp_servers": [],
                    }
                },
            }

        async with AsyncSession(engine, expire_on_commit=False) as session:
            records = await collect_release_records(session, org_id=_ORG_ID, tickets=["FAR-101"], now=_NOW)
            run = await session.get(Run, _RUN_1)
            snapshot = await session.get(PipelineSnapshot, _SNAPSHOT_ID)
        assert run is not None
        assert snapshot is not None
        expected = sha256_hex(encode_run_record(run, agent_provenance=serialize_run_agent_provenance(snapshot, run=run)))
        ref = next(item for item in records.runs if item.run_id == str(_RUN_1))
        assert ref.record_sha256 == expected
        assert ref.record_sha256 != sha256_hex(encode_run_record(run))
