"""Unit tests: the release-evidence CLI build and offline verify."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from farna.cli.main import cli as main_cli
from farna.cli.release_evidence import release_evidence as release_evidence_cli
from farna.core.crypto import generate_keypair
from farna.core.evidence_pack.signing import EvidenceSigningError, public_key_pem_from_private
from farna.core.release_evidence.build import build_release_evidence
from farna.core.release_evidence.collect import CollectedReleaseRecords
from farna.core.release_evidence.model import CheckOutcome, EvidenceGap, RunReference, SkippedCheck, WaiverRecord, build_signoff
from farna.core.release_evidence.range import ReleaseRangeError, build_release_range
from farna.db.models.base import Base
from farna.db.models.org_membership import OrgMembership
from tests.unit.core.release_evidence import test_collect as seed
from tests.unit.core.release_evidence import test_service as service

_ORG = "00000000-0000-0000-0000-0000000000aa"
_RANGE_COMMITS = [
    {"sha": "a" * 40, "subject": "feat(FAR-101): add release evidence", "author_email": "dev@example.com", "message": ""},
]
_CREATED_AT = "2026-12-06T10:00:00+00:00"


def _records() -> CollectedReleaseRecords:
    return CollectedReleaseRecords(
        runs=(RunReference(run_id="run-1", run_number=1, status="complete", record_sha256="d" * 64, matched_refs=("FAR-101",)),),
        check_outcomes=(CheckOutcome(run_id="run-1", check_id="check-1", check_type="regex", outcome="pass", passed=True, score=1.0, error_code=None),),
        skipped_checks=(SkippedCheck(scope="run", run_id="run-1", name="runtime_loop", state="not_applicable", reason="runtime unavailable"),),
        waivers=(WaiverRecord(finding_key="pkg:AGPL-3.0", package_name="pkg", licence="AGPL-3.0", severity="high", kind="waiver", owner_identity="dev@example.com", reason="reviewed", expires_at="2027-01-01T00:00:00+00:00", expired=False),),
        gaps=(EvidenceGap("ci_checks", "not recorded"),),
        matched_tickets=("FAR-101",),
        unmatched_tickets=(),
    )


def _envelope(private_pem: str) -> dict[str, object]:
    range_ = build_release_range("v1.0.0", "v1.1.0", _RANGE_COMMITS)
    return build_release_evidence(
        organisation_id=_ORG,
        exporter_identity="cli-test",
        created_at=_CREATED_AT,
        range_=range_,
        runs=_records().runs,
        check_outcomes=_records().check_outcomes,
        skipped_checks=_records().skipped_checks,
        waivers=_records().waivers,
        gaps=_records().gaps,
        signoff=build_signoff(signer_identity="Dana Signer", signer_emails=("dev@example.com",), range_=range_, signed_at=_CREATED_AT),
        private_key_pem=private_pem,
    )


class TestRegistration:
    def test_the_group_is_registered_on_the_main_cli(self) -> None:
        assert "release-evidence" in main_cli.commands


_BUILD = ["build", "--from-ref", "v1.0.0", "--to-ref", "v1.1.0", "--organisation-id", str(seed._ORG_ID), "--signer", "Rae", "--created-at", _CREATED_AT]


@pytest.fixture
def keys() -> tuple[str, str]:
    return generate_keypair()


@pytest.fixture
def instance(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, keys: tuple[str, str]) -> Path:
    """A seeded SQLite instance with a member, a signing key and a fixed git range."""
    url = f"sqlite+aiosqlite:///{tmp_path / 'cli.db'}"

    async def _setup() -> None:
        engine = create_async_engine(url)
        async with engine.begin() as conn:
            await conn.run_sync(lambda connection: Base.metadata.create_all(connection, tables=service._TABLES))
        await seed._seed(engine)
        async with AsyncSession(engine) as session, session.begin():
            await service._add_member(session, "rae@example.com")
            session.add(OrgMembership(organisation_id=seed._ORG_ID, account_id=seed._ACCOUNT_ID, role="admin"))
        await engine.dispose()

    asyncio.run(_setup())
    settings = SimpleNamespace(database_url=url, evidence_exporter_identity="cli-test", release_signoff_policy="refuse_author")
    monkeypatch.setattr("farna.core.release_evidence.range.collect_git_range", lambda *_args: _RANGE_COMMITS)
    monkeypatch.setattr("farna.core.evidence_pack.signing.resolve_signing_key_pem", lambda *_args: keys[0])
    monkeypatch.setattr("farna.settings.get_settings", lambda: settings)
    return tmp_path


class TestBuildCommand:
    def test_build_writes_a_pack_that_verifies_offline(self, instance: Path, keys: tuple[str, str]) -> None:
        output = instance / "release.zip"

        result = CliRunner().invoke(release_evidence_cli, [*_BUILD, "--signer-email", "rae@example.com", "--ticket", "far-102", "--output", str(output)])

        assert result.exit_code == 0, result.output
        assert "2 tickets, 2 runs" in result.output
        key_path = instance / "key.pem"
        key_path.write_text(keys[1], encoding="utf-8")
        verified = CliRunner().invoke(release_evidence_cli, ["verify", str(output), "--public-key", str(key_path)])
        assert verified.exit_code == 0, verified.output
        assert verified.output.splitlines()[0] == "VALID"
        as_json = CliRunner().invoke(release_evidence_cli, ["verify", str(output), "--public-key", str(key_path), "--json"])
        assert json.loads(as_json.output)["valid"] is True

    @pytest.mark.parametrize(
        ("extra", "reason"),
        [
            ([], "signer_email_missing"),
            (["--signer-email", "dev@example.com"], "signer_is_author"),
        ],
    )
    def test_a_refused_sign_off_exits_non_zero_and_writes_nothing(self, instance: Path, extra: list[str], reason: str) -> None:
        output = instance / "release.zip"
        session_factory = instance / "cli.db"

        result = CliRunner().invoke(release_evidence_cli, [*_BUILD, *extra, "--output", str(output)])

        assert result.exit_code == 1
        assert f"sign-off refused ({reason})" in result.output
        assert not output.exists()
        with closing(sqlite3.connect(session_factory)) as connection:
            assert connection.execute("select outcome, reason_code from release_evidence_records").fetchall() == [("refused", reason)]

    def test_a_second_approver_under_the_default_policy_still_refuses_an_author(self, instance: Path) -> None:
        result = CliRunner().invoke(
            release_evidence_cli,
            [*_BUILD, "--signer-email", "dev@example.com", "--second-approver", "Rae", "--second-approver-email", "rae@example.com", "--output", str(instance / "r.zip")],
        )

        assert "sign-off refused (signer_is_author)" in result.output

    @pytest.mark.parametrize(
        ("extra", "message"),
        [
            (["--ticket", "nonsense"], "not a ticket id"),
            (["--ticket", "FAR-1 and more"], "not a ticket id"),
            (["--second-approver-email", "a@b.com"], "needs --second-approver"),
            (["--second-approver", " "], "--second-approver must not be blank"),
            (["--signer", " "], "--signer must not be blank"),
        ],
    )
    def test_bad_options_are_rejected(self, extra: list[str], message: str) -> None:
        result = CliRunner().invoke(release_evidence_cli, [*_BUILD, *extra])

        assert result.exit_code != 0
        assert message in result.output

    def test_a_bad_organisation_id_is_rejected(self) -> None:
        result = CliRunner().invoke(release_evidence_cli, ["build", "--from-ref", "a", "--to-ref", "b", "--organisation-id", "not-a-uuid", "--signer", "x"])

        assert result.exit_code != 0
        assert "not a UUID" in result.output

    def test_a_bad_run_id_is_rejected(self) -> None:
        result = CliRunner().invoke(release_evidence_cli, [*_BUILD, "--run-id", "nope"])

        assert result.exit_code != 0
        assert "not a UUID" in result.output

    def test_a_git_range_error_is_reported_cleanly(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def _raise(*_args: object) -> list[dict[str, str]]:
            raise ReleaseRangeError("git log failed for range a..b")

        monkeypatch.setattr("farna.core.release_evidence.range.collect_git_range", _raise)
        result = CliRunner().invoke(release_evidence_cli, _BUILD)

        assert result.exit_code != 0
        assert "git log failed" in result.output

    def test_a_missing_signing_key_fails_closed(self, instance: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        def _no_key(*_args: object) -> str:
            raise EvidenceSigningError("No evidence signing key configured")

        monkeypatch.setattr("farna.core.evidence_pack.signing.resolve_signing_key_pem", _no_key)
        result = CliRunner().invoke(release_evidence_cli, [*_BUILD, "--signer-email", "rae@example.com", "--output", str(instance / "r.zip")])

        assert result.exit_code != 0
        assert "No evidence signing key configured" in result.output
        assert not (instance / "r.zip").exists()


class TestVerifyCommand:
    def _write(self, tmp_path: Path, private_pem: str) -> tuple[Path, Path]:
        manifest_path = tmp_path / "manifest.json"
        manifest_path.write_text(json.dumps(_envelope(private_pem)), encoding="utf-8")
        key_path = tmp_path / "key.pem"
        key_path.write_text(public_key_pem_from_private(private_pem), encoding="utf-8")
        return manifest_path, key_path

    def test_a_valid_manifest_exits_zero(self, tmp_path: Path) -> None:
        private_pem, _public_pem = generate_keypair()
        manifest_path, key_path = self._write(tmp_path, private_pem)
        result = CliRunner().invoke(release_evidence_cli, ["verify", str(manifest_path), "--public-key", str(key_path)])

        assert result.exit_code == 0, result.output
        assert result.output.splitlines()[0] == "VALID"

    def test_a_tampered_manifest_exits_one(self, tmp_path: Path) -> None:
        private_pem, _public_pem = generate_keypair()
        manifest_path, key_path = self._write(tmp_path, private_pem)
        document = json.loads(manifest_path.read_text(encoding="utf-8"))
        document["manifest"]["signoff"]["authored_in_window"] = False
        manifest_path.write_text(json.dumps(document), encoding="utf-8")

        result = CliRunner().invoke(release_evidence_cli, ["verify", str(manifest_path), "--public-key", str(key_path)])

        assert result.exit_code == 1
        assert result.output.splitlines()[0] == "INVALID"

    def test_json_output_is_emitted(self, tmp_path: Path) -> None:
        private_pem, _public_pem = generate_keypair()
        manifest_path, key_path = self._write(tmp_path, private_pem)
        result = CliRunner().invoke(release_evidence_cli, ["verify", str(manifest_path), "--public-key", str(key_path), "--json"])

        payload = json.loads(result.output)
        assert payload["valid"] is True

    def test_non_json_manifest_is_reported(self, tmp_path: Path) -> None:
        manifest_path = tmp_path / "manifest.json"
        manifest_path.write_text("not json", encoding="utf-8")
        key_path = tmp_path / "key.pem"
        key_path.write_text(generate_keypair()[1], encoding="utf-8")
        result = CliRunner().invoke(release_evidence_cli, ["verify", str(manifest_path), "--public-key", str(key_path)])

        assert result.exit_code != 0
        assert "could not read the release-evidence manifest" in result.output

    def test_a_non_object_root_is_reported(self, tmp_path: Path) -> None:
        manifest_path = tmp_path / "manifest.json"
        manifest_path.write_text("[]", encoding="utf-8")
        key_path = tmp_path / "key.pem"
        key_path.write_text(generate_keypair()[1], encoding="utf-8")
        result = CliRunner().invoke(release_evidence_cli, ["verify", str(manifest_path), "--public-key", str(key_path)])

        assert result.exit_code != 0
        assert "must be a JSON object" in result.output


class TestRegistrationConflict:
    def test_conflicting_release_evidence_registration_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import farna.cli.main as cli_main

        monkeypatch.setitem(cli_main.cli.commands, "release-evidence", object())

        with pytest.raises(RuntimeError, match="already registered"):
            cli_main._init_once_register_release_evidence_command()


class TestUnreadablePublicKey:
    def test_an_unreadable_key_is_reported(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        private_pem, _public_pem = generate_keypair()
        manifest_path = tmp_path / "manifest.json"
        manifest_path.write_text(json.dumps(_envelope(private_pem)), encoding="utf-8")
        key_path = tmp_path / "key.pem"
        key_path.write_text("placeholder", encoding="utf-8")
        original_read_text = Path.read_text

        def _selective_read(self: Path, *args: object, **kwargs: object) -> str:
            if self == key_path:
                raise OSError("permission denied")
            return original_read_text(self, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", _selective_read)
        result = CliRunner().invoke(release_evidence_cli, ["verify", str(manifest_path), "--public-key", str(key_path)])

        assert result.exit_code != 0
        assert "could not read the public key" in result.output


class TestPackVerifyFailures:
    def test_a_corrupt_pack_is_invalid(self, tmp_path: Path) -> None:
        pack_path = tmp_path / "pack.zip"
        pack_path.write_bytes(b"PK broken")
        key_path = tmp_path / "key.pem"
        key_path.write_text(generate_keypair()[1], encoding="utf-8")

        result = CliRunner().invoke(release_evidence_cli, ["verify", str(pack_path), "--public-key", str(key_path)])

        assert result.exit_code == 1
        assert result.output.splitlines()[0] == "INVALID"

    def test_an_unreadable_key_is_invalid(self, tmp_path: Path) -> None:
        pack_path = tmp_path / "pack.zip"
        pack_path.write_bytes(b"PK broken")
        key_path = tmp_path / "key.pem"
        key_path.write_bytes(b"\xff\xfe\x00")

        result = CliRunner().invoke(release_evidence_cli, ["verify", str(pack_path), "--public-key", str(key_path)])

        assert result.exit_code == 1
        assert "could not read the pack or the public key" in result.output

    def test_an_unopenable_artefact_falls_back_to_the_manifest_reader(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from farna.cli import release_evidence as cli_module

        def _refuse(*_args: object, **_kwargs: object) -> object:
            raise OSError("denied")

        monkeypatch.setattr(Path, "open", _refuse)

        assert cli_module._is_zip(tmp_path / "pack.zip") is False
