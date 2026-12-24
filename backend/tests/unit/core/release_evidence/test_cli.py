"""Unit tests: the release-evidence CLI build and offline verify (FAR-2936)."""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from farna.cli.main import cli as main_cli
from farna.cli.release_evidence import release_evidence as release_evidence_cli
from farna.core.crypto import generate_keypair
from farna.core.evidence_pack.signing import EvidenceSigningError, public_key_pem_from_private
from farna.core.release_evidence.build import build_release_evidence
from farna.core.release_evidence.collect import CollectedReleaseRecords
from farna.core.release_evidence.model import CheckOutcome, EvidenceGap, RunReference, SkippedCheck, WaiverRecord, build_signoff
from farna.core.release_evidence.range import ReleaseRangeError, build_release_range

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


async def _fake_collect(*_args: object, **_kwargs: object) -> CollectedReleaseRecords:
    return _records()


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


class TestBuildCommand:
    def test_build_signs_a_manifest_that_verifies_offline(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        private_pem, public_pem = generate_keypair()
        output = tmp_path / "release-evidence.json"
        monkeypatch.setattr("farna.core.release_evidence.collect_git_range", lambda *_args: _RANGE_COMMITS)
        monkeypatch.setattr("farna.cli.release_evidence._collect", _fake_collect)
        monkeypatch.setattr("farna.core.evidence_pack.signing.resolve_signing_key_pem", lambda: private_pem)
        monkeypatch.setattr("farna.settings.get_settings", lambda: SimpleNamespace(database_url="sqlite+aiosqlite://", evidence_exporter_identity="cli-test"))

        result = CliRunner().invoke(
            release_evidence_cli,
            [
                "build",
                "--from-ref",
                "v1.0.0",
                "--to-ref",
                "v1.1.0",
                "--organisation-id",
                _ORG,
                "--signer",
                "Dana Signer",
                "--signer-email",
                "dev@example.com",
                "--created-at",
                _CREATED_AT,
                "--output",
                str(output),
            ],
        )

        assert result.exit_code == 0, result.output
        envelope = json.loads(output.read_text(encoding="utf-8"))
        key_path = tmp_path / "key.pem"
        key_path.write_text(public_pem, encoding="utf-8")
        verified = CliRunner().invoke(release_evidence_cli, ["verify", str(output), "--public-key", str(key_path)])
        assert verified.exit_code == 0, verified.output
        assert envelope["manifest"]["release"]["tickets"] == ["FAR-101"]
        assert envelope["manifest"]["signoff"]["authored_in_window"] is True

    def test_build_without_a_signer_email_records_a_gap(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        private_pem, _public_pem = generate_keypair()
        output = tmp_path / "release-evidence.json"
        monkeypatch.setattr("farna.core.release_evidence.collect_git_range", lambda *_args: _RANGE_COMMITS)
        monkeypatch.setattr("farna.cli.release_evidence._collect", _fake_collect)
        monkeypatch.setattr("farna.core.evidence_pack.signing.resolve_signing_key_pem", lambda: private_pem)
        monkeypatch.setattr("farna.settings.get_settings", lambda: SimpleNamespace(database_url="sqlite+aiosqlite://", evidence_exporter_identity="cli-test"))

        result = CliRunner().invoke(
            release_evidence_cli,
            ["build", "--from-ref", "a", "--to-ref", "b", "--organisation-id", _ORG, "--signer", "Dana", "--created-at", _CREATED_AT, "--output", str(output)],
        )

        assert result.exit_code == 0, result.output
        manifest = json.loads(output.read_text(encoding="utf-8"))["manifest"]
        gaps = {gap["signal"] for gap in manifest["negative_evidence"]["gaps"]}
        assert "signer_authorship" in gaps
        assert manifest["signoff"]["authored_in_window"] is False

    def test_a_bad_organisation_id_is_rejected(self) -> None:
        result = CliRunner().invoke(release_evidence_cli, ["build", "--from-ref", "a", "--to-ref", "b", "--organisation-id", "not-a-uuid", "--signer", "x"])

        assert result.exit_code != 0
        assert "not a UUID" in result.output

    def test_a_bad_run_id_is_rejected(self) -> None:
        result = CliRunner().invoke(release_evidence_cli, ["build", "--from-ref", "a", "--to-ref", "b", "--organisation-id", _ORG, "--signer", "x", "--run-id", "nope"])

        assert result.exit_code != 0
        assert "not a UUID" in result.output

    def test_a_git_range_error_is_reported_cleanly(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def _raise(*_args: object) -> list[dict[str, str]]:
            raise ReleaseRangeError("git log failed for range a..b")

        monkeypatch.setattr("farna.core.release_evidence.collect_git_range", _raise)
        result = CliRunner().invoke(release_evidence_cli, ["build", "--from-ref", "a", "--to-ref", "b", "--organisation-id", _ORG, "--signer", "x"])

        assert result.exit_code != 0
        assert "git log failed" in result.output

    def test_a_missing_signing_key_fails_closed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("farna.core.release_evidence.collect_git_range", lambda *_args: _RANGE_COMMITS)
        monkeypatch.setattr("farna.cli.release_evidence._collect", _fake_collect)
        monkeypatch.setattr("farna.settings.get_settings", lambda: SimpleNamespace(database_url="sqlite+aiosqlite://", evidence_exporter_identity="cli-test"))

        def _no_key() -> str:
            raise EvidenceSigningError("No evidence signing key configured")

        monkeypatch.setattr("farna.core.evidence_pack.signing.resolve_signing_key_pem", _no_key)
        result = CliRunner().invoke(release_evidence_cli, ["build", "--from-ref", "a", "--to-ref", "b", "--organisation-id", _ORG, "--signer", "x"])

        assert result.exit_code != 0
        assert "No evidence signing key configured" in result.output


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


class TestCollectWiring:
    @pytest.mark.asyncio
    async def test_collect_opens_a_session_and_disposes_the_engine(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from farna.cli import release_evidence as cli_module

        async def _fake_collect(*_args: object, **_kwargs: object) -> CollectedReleaseRecords:
            return _records()

        monkeypatch.setattr("farna.core.release_evidence.collect.collect_release_records", _fake_collect)
        records = await cli_module._collect("sqlite+aiosqlite://", uuid.uuid4(), ["FAR-101"], [])

        assert records.matched_tickets == ("FAR-101",)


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
