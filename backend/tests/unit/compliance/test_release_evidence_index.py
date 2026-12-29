"""The evidence index's release rows and the release pack export route."""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from farna.api.dependencies import require_entitlement_any_credential
from farna.api.main import app
from farna.api.models.problem import ProblemException
from farna.api.routes import compliance
from farna.auth.jwt import TenantPrincipal
from farna.compliance import evidence_index
from farna.compliance.artifacts import ARTIFACT_RELEASE_EVIDENCE
from farna.core.crypto import generate_keypair
from farna.core.evidence_pack.signing import EvidenceSigningError
from farna.db.models.base import Base
from farna.db.models.release_evidence import ReleaseEvidenceRecord
from tests.unit.api.route_introspection import get_all_apiroutes, get_credential_kind, get_permission_tag
from tests.unit.core.release_evidence._release_support import release_pack, resigned

_TABLES = {"accounts", "organisations", "pipelines", "pipeline_snapshots", "runs", "checks", "check_results", "hitl_claims", "audit_events", "audit_chain_heads", "release_evidence_records"}
_ORG = uuid.UUID("aaaaaaaa-0000-0000-0000-00000000000a")
_OTHER = uuid.UUID("aaaaaaaa-0000-0000-0000-00000000000b")
_AT = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
_PRIVATE, _PUBLIC = generate_keypair()


@pytest.fixture
async def session() -> AsyncGenerator[AsyncSession, None]:
    engine = create_async_engine("sqlite+aiosqlite://")
    tables = [table for table in Base.metadata.sorted_tables if table.name in _TABLES]
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=tables))
        await conn.exec_driver_sql("PRAGMA foreign_keys = OFF")
    async with async_sessionmaker(engine, expire_on_commit=False)() as db_session:
        yield db_session
    await engine.dispose()


@pytest.fixture(autouse=True)
def _published_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(evidence_index, "configured_public_key_pem", lambda: _PUBLIC)


def _record(*, org_id: uuid.UUID = _ORG, pack: bytes | None = None, from_ref: str = "v1.0.0", to_ref: str = "v1.1.0", age: int = 0, outcome: str = "signed") -> ReleaseEvidenceRecord:
    if outcome == "signed" and pack is None:
        pack = release_pack(_PRIVATE, org=str(org_id), from_ref=from_ref, to_ref=to_ref)
    return ReleaseEvidenceRecord(
        id=uuid.uuid4(),
        organisation_id=org_id,
        from_ref=from_ref,
        to_ref=to_ref,
        head_sha="a" * 40,
        outcome=outcome,
        detail="x",
        policy="refuse_author",
        signer_identity="Rae",
        commit_shas=["a" * 40],
        tickets=["FAR-101"],
        run_count=1,
        pack_size=len(pack) if pack is not None else None,
        pack_zip=pack,
        created_at=_AT - timedelta(days=age),
    )


async def _index(session: AsyncSession, *records: ReleaseEvidenceRecord, **kwargs: object) -> evidence_index.EvidenceIndex:
    session.add_all(records)
    await session.commit()
    return await evidence_index.build_evidence_index(session, _ORG, **kwargs)


def _entry(index: evidence_index.EvidenceIndex) -> evidence_index.ArtifactEntry:
    return next(entry for entry in index.artifacts if entry.artifact_type == ARTIFACT_RELEASE_EVIDENCE)


class TestReleaseRows:
    async def test_one_verified_row_per_release_with_a_link(self, session: AsyncSession) -> None:
        newest = _record()

        index = await _index(session, newest, _record(age=1), _record(from_ref="v0.9.0", to_ref="v1.0.0", age=2), _record(outcome="refused", to_ref="v9"))

        assert [(row.from_ref, row.verification_status) for row in index.releases] == [("v1.0.0", "verified"), ("v0.9.0", "verified")]
        assert index.releases[0].release_id == str(newest.id)
        assert index.releases[0].pack_path == f"/api/v1/compliance/release-evidence/{newest.id}/pack"
        entry = _entry(index)
        assert entry.status == "present"
        assert entry.record_count == 2
        assert entry.detail["releases_invalid"] == 0

    async def test_a_tampered_stored_pack_reads_invalid(self, session: AsyncSession) -> None:
        index = await _index(session, _record(pack=b"PK rubbish"))

        assert index.releases[0].verification_status == "invalid"
        assert index.releases[0].verification_detail
        assert _entry(index).detail["releases_invalid"] == 1

    async def test_a_pack_swapped_from_another_release_reads_invalid(self, session: AsyncSession) -> None:
        other = release_pack(_PRIVATE, org=str(_ORG), from_ref="v7", to_ref="v8")

        index = await _index(session, _record(pack=other))

        assert index.releases[0].verification_status == "invalid"
        assert "different release" in (index.releases[0].verification_detail or "")

    async def test_a_ref_longer_than_the_column_is_verified_against_the_normalised_form(self, session: AsyncSession) -> None:
        long_ref = "v" * 300
        pack = release_pack(_PRIVATE, org=str(_ORG), from_ref=long_ref, to_ref="v2")

        index = await _index(session, _record(pack=pack, from_ref=long_ref[:255], to_ref="v2"))

        assert index.releases[0].verification_status == "verified"

    async def test_non_string_manifest_refs_read_invalid(self, session: AsyncSession) -> None:
        pack = resigned(release_pack(_PRIVATE, org=str(_ORG)), _PRIVATE, lambda manifest: manifest["release"].update(from_ref=None, to_ref=None))

        index = await _index(session, _record(pack=pack))

        assert index.releases[0].verification_status == "invalid"
        assert "different release" in (index.releases[0].verification_detail or "")

    async def test_a_rotated_key_is_not_checked_rather_than_invalid(self, session: AsyncSession) -> None:
        old = release_pack(generate_keypair()[0], org=str(_ORG))

        index = await _index(session, _record(pack=old))

        assert index.releases[0].verification_status == "not_checked"

    async def test_no_signing_key_is_not_checked(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
        def _none() -> str:
            raise EvidenceSigningError("none")

        monkeypatch.setattr(evidence_index, "configured_public_key_pem", _none)

        index = await _index(session, _record())

        assert index.releases[0].verification_status == "not_checked"

    @pytest.mark.parametrize(("limit", "value"), [("_RELEASE_VERIFY_LIMIT", 0), ("_RELEASE_VERIFY_MAX_BYTES", 1)])
    async def test_verification_work_is_bounded(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, limit: str, value: int) -> None:
        monkeypatch.setattr(evidence_index, limit, value)

        index = await _index(session, _record())

        assert index.releases[0].verification_status == "not_checked"

    async def test_the_row_list_is_capped_and_says_so(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(evidence_index, "_RELEASE_ROW_LIMIT", 1)

        index = await _index(session, _record(), _record(to_ref="v1.2.0", age=1))

        assert len(index.releases) == 1
        assert _entry(index).record_count == 2
        assert _entry(index).detail["releases_truncated"] is True

    async def test_another_organisations_release_is_never_listed(self, session: AsyncSession) -> None:
        index = await _index(session, _record(org_id=_OTHER))

        assert not index.releases
        assert _entry(index).status == "absent"

    async def test_the_audit_period_applies(self, session: AsyncSession) -> None:
        index = await _index(session, _record(), period_to=_AT - timedelta(days=1))

        assert not index.releases
        assert "audit period" in (_entry(index).absence_reason or "")


def _principal(org_id: uuid.UUID) -> TenantPrincipal:
    return TenantPrincipal(username="admin@example.com", organisation_id=org_id, account_id=uuid.uuid4(), org_role="admin")


class TestPackExport:
    async def test_it_returns_the_stored_pack_as_an_attachment(self, session: AsyncSession) -> None:
        record = _record()
        session.add(record)
        await session.commit()

        response = await compliance.get_release_evidence_pack_endpoint(release_id=record.id, session=session, principal=_principal(_ORG))

        assert response.body == record.pack_zip
        assert response.media_type == "application/zip"
        assert str(record.id) in response.headers["content-disposition"]

    @pytest.mark.parametrize(("org_id", "outcome"), [(_OTHER, "signed"), (_ORG, "refused")])
    async def test_another_orgs_or_a_refused_record_is_not_found(self, session: AsyncSession, org_id: uuid.UUID, outcome: str) -> None:
        record = _record(outcome=outcome)
        session.add(record)
        await session.commit()

        with pytest.raises(HTTPException) as caught:
            await compliance.get_release_evidence_pack_endpoint(release_id=record.id, session=session, principal=_principal(org_id))

        assert caught.value.status_code == 404

    def test_the_route_is_gated_by_permission_and_entitlement(self) -> None:
        (route,) = [route for route in get_all_apiroutes(app) if route.path == "/api/v1/compliance/release-evidence/{release_id}/pack"]

        tag = get_permission_tag(route)
        assert tag is not None
        assert tag["permission"] == "audit.manage"
        assert tag["permission_kind"] == "tenant_or_api_key"
        entitlement_keys: set[str] = set()
        for dependency in route.dependencies:
            for cell in getattr(dependency.dependency, "__closure__", None) or ():
                try:
                    value = cell.cell_contents
                except ValueError:  # pragma: no cover - empty cell
                    continue
                if isinstance(value, str):
                    entitlement_keys.add(value)
        assert "audit_evidence" in entitlement_keys
        # A new read must accept the mk_ credential (the shrink-only JWT-only
        # allowlist cannot grow), while the admin permission keeps the role gate.
        assert get_credential_kind(route) == "any_credential"


class _PlanStub:
    def __init__(self, entitlements: set[str], enabled: bool) -> None:
        self._entitlements = entitlements
        self._enabled = enabled

    def entitlements(self) -> frozenset[str]:
        return frozenset(self._entitlements)

    def feature_enabled(self, flag: str) -> bool:
        return self._enabled


class TestAuditEvidenceEntitlement:
    def _gate(self):
        return require_entitlement_any_credential("audit_evidence").dependency

    def test_an_entitled_plan_is_allowed(self) -> None:
        assert self._gate()(ctx=_PlanStub({"audit_evidence"}, True)) is None

    def test_a_plan_without_the_entitlement_is_refused(self) -> None:
        with pytest.raises(ProblemException) as caught:
            self._gate()(ctx=_PlanStub(set(), True))

        assert caught.value.status_code == 402
        assert caught.value.problem.instance == "audit_evidence"
        assert "not available on your plan" in caught.value.detail

    def test_a_plan_whose_flags_are_all_switched_off_is_refused(self) -> None:
        with pytest.raises(ProblemException) as caught:
            self._gate()(ctx=_PlanStub({"audit_evidence"}, False))

        assert caught.value.status_code == 402
        assert caught.value.problem.instance == "audit_evidence"
        assert "not enabled for this organisation" in caught.value.detail
