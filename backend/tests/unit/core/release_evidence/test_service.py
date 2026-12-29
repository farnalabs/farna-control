"""Release sign-off and pack build against a real SQLite database."""

from __future__ import annotations

import io
import json
import uuid
import zipfile
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine

from farna.core.crypto import generate_keypair
from farna.core.release_evidence.pack import verify_release_pack
from farna.core.release_evidence.range import ReleaseRange, build_release_range
from farna.core.release_evidence.records import load_signoff_history, resolve_members
from farna.core.release_evidence.service import ReleaseBuildRequest, ReleaseBuildResult, build_and_record_release
from farna.core.release_evidence.signoff import Approver
from farna.db.models.account import Account
from farna.db.models.audit_event import AuditChainHead, AuditEvent
from farna.db.models.base import Base
from farna.db.models.licence_gate import LicenceGateWaiver
from farna.db.models.org_membership import OrgMembership
from farna.db.models.release_evidence import ReleaseEvidenceRecord
from tests.unit.core.release_evidence import test_collect as seed

pytestmark = pytest.mark.asyncio

_AT = "2026-12-06T10:00:00+00:00"
_SECRET = "ghp_00112233445566778899aabbccddeeff00112233"
_TABLES = [*seed._TABLES, OrgMembership.__table__, ReleaseEvidenceRecord.__table__, AuditEvent.__table__, AuditChainHead.__table__]


@pytest_asyncio.fixture
async def engine(tmp_path) -> AsyncIterator[AsyncEngine]:
    created = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'service.db'}")
    async with created.begin() as conn:
        await conn.run_sync(lambda connection: Base.metadata.create_all(connection, tables=_TABLES))
    await seed._seed(created)
    async with AsyncSession(created) as session, session.begin():
        await _add_member(session, "rae@example.com")
        await _add_member(session, "sam@example.com", scim_emails=[{"value": "Sam.Alias@Example.com"}, "junk"])
        await _add_member(session, "gone@example.com", deactivated_at=datetime(2026, 1, 1, tzinfo=UTC))
        await _add_member(session, "other-org@example.com", org_id=seed._OTHER_ORG_ID)
        session.add(OrgMembership(organisation_id=seed._ORG_ID, account_id=seed._ACCOUNT_ID, role="admin"))
    try:
        yield created
    finally:
        await created.dispose()


async def _add_member(session: AsyncSession, email: str, *, org_id: uuid.UUID = seed._ORG_ID, **membership: object) -> None:
    account_id = uuid.uuid4()
    session.add(Account(id=account_id, email=email, display_name=email, kind="human", auth_provider="local", active=True))
    await session.flush()
    session.add(OrgMembership(organisation_id=org_id, account_id=account_id, role="viewer", **membership))


def _range(subject: str = "feat(FAR-101): x", sha: str = "a" * 40) -> ReleaseRange:
    return build_release_range("v1", "v2", [{"sha": sha, "subject": subject, "author_email": "dev@example.com"}])


def _request(**overrides: object) -> ReleaseBuildRequest:
    base = ReleaseBuildRequest(
        org_id=seed._ORG_ID,
        range_=_range(),
        policy="refuse_author",
        signer=Approver(identity="Rae", emails=("RAE@example.com",)),
        second=None,
        created_at=_AT,
        exporter_identity="service-test",
    )
    return replace(base, **overrides)


async def _build(engine: AsyncEngine, request: ReleaseBuildRequest, private_pem: str) -> ReleaseBuildResult:
    async with AsyncSession(engine, expire_on_commit=False) as session, session.begin():
        return await build_and_record_release(session, request, signing_key=lambda: private_pem)


async def _rows(engine: AsyncEngine, model: type) -> list:
    async with AsyncSession(engine) as session:
        return list((await session.execute(select(model))).scalars().all())


def _release_manifest(pack: bytes) -> dict:
    with zipfile.ZipFile(io.BytesIO(pack)) as archive:
        return json.loads(archive.read("release-evidence.json"))["manifest"]


class TestMembers:
    async def test_only_active_members_of_this_organisation_resolve(self, engine: AsyncEngine) -> None:
        async with AsyncSession(engine) as session:
            members = await resolve_members(session, org_id=seed._ORG_ID, emails=["SAM@example.com", "gone@example.com", "other-org@example.com"])

        assert [member.email for member in members] == ["sam@example.com"]
        assert members[0].known_emails == {"sam@example.com", "sam.alias@example.com"}

    async def test_no_email_resolves_nobody(self, engine: AsyncEngine) -> None:
        async with AsyncSession(engine) as session:
            assert not await resolve_members(session, org_id=seed._ORG_ID, emails=["", " "])


class TestRefusal:
    async def test_an_author_sign_off_is_refused_recorded_and_audited(self, engine: AsyncEngine) -> None:
        private_pem, _public = generate_keypair()

        result = await _build(engine, _request(signer=Approver(identity="Dev", emails=("dev@example.com",))), private_pem)

        assert result.pack is None
        assert result.decision.reason_code == "signer_is_author"
        (row,) = await _rows(engine, ReleaseEvidenceRecord)
        assert row.outcome == "refused"
        assert row.reason_code == "signer_is_author"
        (audit,) = await _rows(engine, AuditEvent)
        assert audit.event_type == "release_evidence.signoff_refused"
        assert audit.resource_id == row.id
        assert audit.account_id == seed._ACCOUNT_ID

    async def test_a_refusal_needs_no_signing_key(self, engine: AsyncEngine) -> None:
        def _no_key() -> str:
            raise AssertionError("the key must not be resolved for a refusal")

        async with AsyncSession(engine) as session, session.begin():
            result = await build_and_record_release(session, _request(signer=Approver(identity="x", emails=())), signing_key=_no_key)

        assert result.decision.reason_code == "signer_email_missing"

    async def test_a_later_accepted_pack_lists_the_refusal(self, engine: AsyncEngine) -> None:
        private_pem, public_pem = generate_keypair()
        await _build(engine, _request(signer=Approver(identity="Dev", emails=("dev@example.com",))), private_pem)
        await _build(engine, _request(range_=_range(sha="b" * 40), signer=Approver(identity="x", emails=())), private_pem)

        result = await _build(engine, _request(), private_pem)

        assert result.pack is not None
        assert verify_release_pack(result.pack, public_key_pem=public_pem).valid is True
        history = _release_manifest(result.pack)["negative_evidence"]["signoff_history"]
        assert [entry["reason_code"] for entry in history] == ["signer_is_author"]


class TestAccepted:
    async def test_the_pack_carries_runs_negative_evidence_and_is_stored(self, engine: AsyncEngine) -> None:
        private_pem, public_pem = generate_keypair()

        result = await _build(engine, _request(declared_tickets=("FAR-102",)), private_pem)

        assert result.pack is not None
        assert (result.ticket_count, result.run_count, result.waiver_count) == (2, 2, 2)
        assert verify_release_pack(result.pack, public_key_pem=public_pem).valid is True
        manifest = _release_manifest(result.pack)
        assert manifest["release"]["declared_tickets"] == ["FAR-102"]
        negative = manifest["negative_evidence"]
        assert (negative["evaluations"]["passed"], negative["evaluations"]["failed"]) == (1, 1)
        assert "node_output_edge" in {check["name"] for check in negative["skipped_checks"]}
        assert all(waiver["owner_identity"] and waiver["expires_at"] for waiver in negative["waivers"])
        (row,) = await _rows(engine, ReleaseEvidenceRecord)
        assert row.outcome == "signed"
        assert row.run_count == 2
        (audit,) = await _rows(engine, AuditEvent)
        assert audit.event_type == "release_evidence.pack_signed"

    async def test_declared_tickets_are_canonicalised(self, engine: AsyncEngine) -> None:
        private_pem, _public = generate_keypair()

        result = await _build(engine, _request(declared_tickets=("far-102",)), private_pem)

        assert result.pack is not None
        assert _release_manifest(result.pack)["release"]["declared_tickets"] == ["FAR-102"]

    async def test_an_invalid_declared_ticket_is_refused_before_any_record_is_written(self, engine: AsyncEngine) -> None:
        private_pem, _public = generate_keypair()

        with pytest.raises(ValueError, match="not a ticket id"):
            await _build(engine, _request(declared_tickets=("NOT-A-TICKET",)), private_pem)

        assert not await _rows(engine, ReleaseEvidenceRecord)

    async def test_an_author_with_an_independent_second_approver_is_recorded(self, engine: AsyncEngine) -> None:
        private_pem, _public = generate_keypair()

        result = await _build(
            engine,
            _request(policy="second_approver", signer=Approver(identity="Dev", emails=("dev@example.com",)), second=Approver(identity="Sam", emails=("sam@example.com",))),
            private_pem,
        )

        assert result.pack is not None
        (row,) = await _rows(engine, ReleaseEvidenceRecord)
        assert row.second_approver_identity == "Sam"
        assert "sam.alias@example.com" in row.second_approver_email

    async def test_no_credential_reaches_the_pack_or_the_record(self, engine: AsyncEngine) -> None:
        private_pem, public_pem = generate_keypair()
        async with AsyncSession(engine) as session, session.begin():
            for waiver in (await session.execute(select(LicenceGateWaiver))).scalars():
                waiver.reason = f"approved with {_SECRET}"
        request = _request(range_=_range(subject=f"feat(FAR-101): token {_SECRET}"), signer=Approver(identity=f"Rae {_SECRET}", emails=("rae@example.com",)))

        result = await _build(engine, request, private_pem)

        assert result.pack is not None
        with zipfile.ZipFile(io.BytesIO(result.pack)) as archive:
            contents = b"".join(archive.read(name) for name in archive.namelist())
        assert _SECRET.encode() not in contents
        assert b"approved with" in contents
        assert verify_release_pack(result.pack, public_key_pem=public_pem).valid is True
        (row,) = await _rows(engine, ReleaseEvidenceRecord)
        assert _SECRET not in row.signer_identity

    async def test_a_capped_history_scan_is_named_as_a_gap(self, engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch) -> None:
        private_pem, _public = generate_keypair()
        monkeypatch.setattr("farna.core.release_evidence.records._HISTORY_SCAN_LIMIT", 0)
        await _build(engine, _request(signer=Approver(identity="x", emails=())), private_pem)

        result = await _build(engine, _request(), private_pem)

        assert result.pack is not None
        gaps = {gap["signal"] for gap in _release_manifest(result.pack)["negative_evidence"]["gaps"]}
        assert "signoff_history" in gaps

    async def test_history_is_scoped_to_the_organisation(self, engine: AsyncEngine) -> None:
        private_pem, _public = generate_keypair()
        await _build(engine, _request(), private_pem)

        async with AsyncSession(engine) as session:
            history, capped = await load_signoff_history(session, org_id=seed._OTHER_ORG_ID, range_=_range())

        assert not history
        assert capped is False
