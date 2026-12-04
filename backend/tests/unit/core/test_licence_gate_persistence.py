"""FAR-2935 — baseline capture, waiver expiry and verdict persistence.

Runs against real SQLite with the gate tables created from the ORM metadata.
This proves the database-side contract the pure tests cannot: a baseline is
written only for a real human operator who installs the entry, no rows are
written when acceptance is absent or the owner is not real, the recorded
verdict carries the policy version, and an expired waiver stops suppressing.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine

import farna.db.models  # noqa: F401  (registers every mapper on Base.metadata)
from farna.core.licence_gate.baseline import (
    BaselineError,
    BaselineNotAcceptedError,
    BaselineOwnerError,
    add_waiver,
    capture_baseline,
    load_waiver_views,
    run_gate,
)
from farna.core.licence_gate.policy import default_policy
from farna.core.licence_gate.scanner import Dependency
from farna.core.licence_gate.verdict import evaluate, finding_key
from farna.db.models.account import Account
from farna.db.models.base import Base
from farna.db.models.collection_install import CollectionInstall
from farna.db.models.licence_gate import LicenceGateBaseline, LicenceGateVerdict, LicenceGateWaiver
from farna.db.models.organisation import Organisation

pytestmark = pytest.mark.asyncio(loop_scope="module")

_NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
_ORG_ID = uuid.UUID("aaaaaaaa-0000-0000-0000-000000000001")
_OTHER_ORG_ID = uuid.UUID("aaaaaaaa-0000-0000-0000-000000000002")
_OWNER_ID = uuid.UUID("bbbbbbbb-0000-0000-0000-000000000001")

_TABLES = [
    Organisation.__table__,
    Account.__table__,
    CollectionInstall.__table__,
    LicenceGateBaseline.__table__,
    LicenceGateWaiver.__table__,
    LicenceGateVerdict.__table__,
]


@pytest_asyncio.fixture
async def engine(tmp_path) -> AsyncIterator[AsyncEngine]:
    url = f"sqlite+aiosqlite:///{tmp_path / 'licence_gate.db'}"
    created = create_async_engine(url)
    async with created.begin() as conn:
        await conn.run_sync(lambda connection: Base.metadata.create_all(connection, tables=_TABLES))
    try:
        yield created
    finally:
        await created.dispose()


async def _seed(engine: AsyncEngine, *, account_kind: str = "human") -> uuid.UUID:
    async with AsyncSession(engine) as session, session.begin():
        session.add(Organisation(id=_ORG_ID, name="Org A", slug="org-a"))
        session.add(Organisation(id=_OTHER_ORG_ID, name="Org B", slug="org-b"))
        session.add(
            Account(
                id=_OWNER_ID,
                email="operator@example.com" if account_kind == "human" else None,
                display_name="The Operator",
                kind=account_kind,
                auth_provider="local" if account_kind == "human" else None,
                active=True,
            )
        )
        install_id = uuid.uuid4()
        session.add(
            CollectionInstall(
                install_id=install_id,
                collection_id=uuid.uuid4(),
                collection_version="1.0",
                organisation_id=_ORG_ID,
                status="installed",
                created_by=_OWNER_ID,
            )
        )
    return install_id


def _findings(licence: str = "AGPL-3.0"):
    dependencies = (Dependency(name="package", version="1.0.0", licence=licence, manifest="requirements.txt"),)
    return evaluate(dependencies, default_policy(), (), now=_NOW).findings


async def _count(engine: AsyncEngine, model) -> int:
    async with AsyncSession(engine) as session:
        return int((await session.execute(select(func.count()).select_from(model))).scalar_one())


class TestBaselineCapture:
    async def test_a_human_operator_acceptance_writes_the_baseline_and_waivers(self, engine: AsyncEngine) -> None:
        install_id = await _seed(engine)
        async with AsyncSession(engine, expire_on_commit=False) as session, session.begin():
            baseline = await capture_baseline(
                session,
                org_id=_ORG_ID,
                install_id=install_id,
                findings=_findings(),
                accepted=True,
                reason="reviewed at install",
                now=_NOW,
            )

        assert baseline.accepted_by_account_id == _OWNER_ID
        assert baseline.accepted_by_identity == "operator@example.com"
        assert baseline.policy_version == default_policy().version
        assert baseline.waiver_count == 1
        assert await _count(engine, LicenceGateWaiver) == 1

    async def test_without_explicit_acceptance_nothing_is_written(self, engine: AsyncEngine) -> None:
        install_id = await _seed(engine)
        async with AsyncSession(engine) as session:
            with pytest.raises(BaselineNotAcceptedError):
                await capture_baseline(
                    session,
                    org_id=_ORG_ID,
                    install_id=install_id,
                    findings=_findings(),
                    accepted=False,
                    reason="declined",
                    now=_NOW,
                )

        assert await _count(engine, LicenceGateBaseline) == 0
        assert await _count(engine, LicenceGateWaiver) == 0

    async def test_an_unknown_install_owner_cannot_produce_a_baseline(self, engine: AsyncEngine) -> None:
        install_id = await _seed(engine)
        async with AsyncSession(engine) as session:
            async with session.begin():
                install = (await session.execute(select(CollectionInstall).where(CollectionInstall.install_id == install_id))).scalars().one()
                install.created_by = uuid.uuid4()
            with pytest.raises(BaselineOwnerError, match="does not exist"):
                async with session.begin():
                    await capture_baseline(
                        session,
                        org_id=_ORG_ID,
                        install_id=install_id,
                        findings=_findings(),
                        accepted=True,
                        reason="reviewed",
                        now=_NOW,
                    )

        assert await _count(engine, LicenceGateBaseline) == 0

    async def test_a_service_principal_cannot_accept_a_baseline(self, engine: AsyncEngine) -> None:
        install_id = await _seed(engine, account_kind="service")
        async with AsyncSession(engine) as session:
            with pytest.raises(BaselineOwnerError, match="human operator"):
                await capture_baseline(
                    session,
                    org_id=_ORG_ID,
                    install_id=install_id,
                    findings=_findings(),
                    accepted=True,
                    reason="reviewed",
                    now=_NOW,
                )

        assert await _count(engine, LicenceGateBaseline) == 0

    async def test_an_install_from_another_organisation_is_not_resolved(self, engine: AsyncEngine) -> None:
        install_id = await _seed(engine)
        async with AsyncSession(engine) as session:
            with pytest.raises(BaselineError, match="not found in this organisation"):
                await capture_baseline(
                    session,
                    org_id=_OTHER_ORG_ID,
                    install_id=install_id,
                    findings=_findings(),
                    accepted=True,
                    reason="reviewed",
                    now=_NOW,
                )


class TestGateRun:
    async def test_a_baseline_suppresses_and_the_report_shows_it(self, engine: AsyncEngine) -> None:
        install_id = await _seed(engine)
        manifests = {"requirements.txt": "package==1.0.0\n"}
        async with AsyncSession(engine) as session, session.begin():
            await capture_baseline(
                session,
                org_id=_ORG_ID,
                install_id=install_id,
                findings=_findings(),
                accepted=True,
                reason="accepted at install",
                now=_NOW,
            )
            verdict = await run_gate(
                session,
                org_id=_ORG_ID,
                install_id=install_id,
                manifests=manifests,
                licence_inventory={"package": "AGPL-3.0"},
                now=_NOW,
            )

        assert verdict.verdict == "pass"
        assert verdict.counts["baseline"] == 1
        assert verdict.to_dict()["baseline"][0]["package"] == "package"

    async def test_a_new_violation_fails_after_the_baseline(self, engine: AsyncEngine) -> None:
        install_id = await _seed(engine)
        async with AsyncSession(engine) as session, session.begin():
            await capture_baseline(
                session,
                org_id=_ORG_ID,
                install_id=install_id,
                findings=_findings(),
                accepted=True,
                reason="accepted at install",
                now=_NOW,
            )
            verdict = await run_gate(
                session,
                org_id=_ORG_ID,
                install_id=install_id,
                manifests={"requirements.txt": "package==1.0.0\nnew==2.0.0\n"},
                licence_inventory={"package": "AGPL-3.0", "new": "AGPL-3.0"},
                now=_NOW,
            )

        assert verdict.verdict == "fail"
        assert [finding.package_name for finding in verdict.blocking] == ["new"]

    async def test_an_expired_waiver_stops_suppressing(self, engine: AsyncEngine) -> None:
        install_id = await _seed(engine)
        finding = _findings()[0]
        async with AsyncSession(engine) as session, session.begin():
            await add_waiver(
                session,
                org_id=_ORG_ID,
                install_id=install_id,
                finding=finding,
                owner_account_id=_OWNER_ID,
                reason="temporary exception",
                expires_at=_NOW + timedelta(days=10),
                now=_NOW,
            )
            live = await run_gate(
                session,
                org_id=_ORG_ID,
                install_id=install_id,
                manifests={"requirements.txt": "package==1.0.0\n"},
                licence_inventory={"package": "AGPL-3.0"},
                now=_NOW,
            )
            after_expiry = await run_gate(
                session,
                org_id=_ORG_ID,
                install_id=install_id,
                manifests={"requirements.txt": "package==1.0.0\n"},
                licence_inventory={"package": "AGPL-3.0"},
                now=_NOW + timedelta(days=11),
            )

        assert live.verdict == "pass"
        assert after_expiry.verdict == "fail"
        assert after_expiry.counts["expired_waivers"] == 1

    async def test_every_recorded_verdict_carries_the_policy_version(self, engine: AsyncEngine) -> None:
        install_id = await _seed(engine)
        manifests = {"requirements.txt": "package==1.0.0\n"}
        async with AsyncSession(engine) as session, session.begin():
            first = await run_gate(session, org_id=_ORG_ID, install_id=install_id, manifests=manifests, licence_inventory={"package": "MIT"}, now=_NOW)
            second = await run_gate(session, org_id=_ORG_ID, install_id=install_id, manifests=manifests, licence_inventory={"package": "MIT"}, now=_NOW)

        assert first.verdict_hash == second.verdict_hash
        assert first.policy_version == default_policy().version
        async with AsyncSession(engine) as session:
            rows = (await session.execute(select(LicenceGateVerdict))).scalars().all()
        assert len(rows) == 2
        assert all(row.policy_version == default_policy().version for row in rows)

    async def test_loading_waivers_is_tenant_scoped_through_the_install(self, engine: AsyncEngine) -> None:
        install_id = await _seed(engine)
        async with AsyncSession(engine) as session:
            async with session.begin():
                await capture_baseline(
                    session,
                    org_id=_ORG_ID,
                    install_id=install_id,
                    findings=_findings(),
                    accepted=True,
                    reason="accepted",
                    now=_NOW,
                )
                waivers = await load_waiver_views(session, org_id=_ORG_ID, install_id=install_id)
            with pytest.raises(BaselineError, match="not found in this organisation"):
                await load_waiver_views(session, org_id=_OTHER_ORG_ID, install_id=install_id)

        assert len(waivers) == 1
        assert waivers[0].finding_key == finding_key("package", "AGPL-3.0")


class TestBaselineRefusals:
    async def test_an_install_with_no_operator_cannot_produce_a_baseline(self, engine: AsyncEngine) -> None:
        install_id = await _seed(engine)
        async with AsyncSession(engine) as session:
            async with session.begin():
                install = (await session.execute(select(CollectionInstall).where(CollectionInstall.install_id == install_id))).scalars().one()
                install.created_by = None
            with pytest.raises(BaselineOwnerError, match="records no operator"):
                await capture_baseline(
                    session,
                    org_id=_ORG_ID,
                    install_id=install_id,
                    findings=_findings(),
                    accepted=True,
                    reason="reviewed",
                    now=_NOW,
                )

        assert await _count(engine, LicenceGateBaseline) == 0

    async def test_an_account_with_no_identity_cannot_be_snapshotted(self, engine: AsyncEngine) -> None:
        install_id = await _seed(engine)
        anonymous_id = uuid.uuid4()
        async with AsyncSession(engine) as session:
            async with session.begin():
                session.add(
                    Account(
                        id=anonymous_id,
                        email=None,
                        display_name="",
                        kind="human",
                        auth_provider="local",
                        active=True,
                    )
                )
                install = (await session.execute(select(CollectionInstall).where(CollectionInstall.install_id == install_id))).scalars().one()
                install.created_by = anonymous_id
            with pytest.raises(BaselineOwnerError, match="no identity"):
                await capture_baseline(
                    session,
                    org_id=_ORG_ID,
                    install_id=install_id,
                    findings=_findings(),
                    accepted=True,
                    reason="reviewed",
                    now=_NOW,
                )

        assert await _count(engine, LicenceGateBaseline) == 0

    async def test_an_explicit_waiver_requires_a_reason(self, engine: AsyncEngine) -> None:
        install_id = await _seed(engine)
        async with AsyncSession(engine) as session:
            with pytest.raises(BaselineError, match="reason"):
                await add_waiver(
                    session,
                    org_id=_ORG_ID,
                    install_id=install_id,
                    finding=_findings()[0],
                    owner_account_id=_OWNER_ID,
                    reason=" ",
                    expires_at=_NOW + timedelta(days=1),
                    now=_NOW,
                )

    async def test_an_explicit_waiver_requires_a_future_expiry(self, engine: AsyncEngine) -> None:
        install_id = await _seed(engine)
        async with AsyncSession(engine) as session:
            with pytest.raises(BaselineError, match="future"):
                await add_waiver(
                    session,
                    org_id=_ORG_ID,
                    install_id=install_id,
                    finding=_findings()[0],
                    owner_account_id=_OWNER_ID,
                    reason="reviewed",
                    expires_at=_NOW,
                    now=_NOW,
                )
