"""End-to-end: a real release range produces a pack that verifies offline (FAR-2936, FAR-2922).

This is the composed-system proof. It runs against a real Docker Postgres
(testcontainers, the existing integration harness), seeds the product records a
release covers (runs with work-item refs, check results, seam-scoped guardrail
coverage, and a licence-gate waiver), creates a real git repository with a tag
pair, and drives the REAL ``farna-control release-evidence build`` command in a
separate process so the pack is assembled from the real rows and signed with a
real Ed25519 key.

It proves segregation of duties end to end: an author sign-off under the default
``refuse_author`` policy exits non-zero and records a refusal; under the
server-configured ``second_approver`` policy an independent second approver lets
the author sign off, and the pack records both the policy and the prior refusal
in its sign-off history.

It then proves the offline boundary the hard way: the exported zip pack and its
published public key are handed to a *separate process* running
``farna-control release-evidence verify`` with a scrubbed environment (no
``DATABASE_URL``, no ``SECRET_KEY``, no signing-key variable, no Farna service
running). That process exits 0 and prints ``VALID``. Finally the pack is
tampered and the same offline command must reject it.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from farna.api.routes import audit as audit_route
from farna.binding_snapshot.build import build_slot_snapshots
from farna.core.crypto import generate_keypair
from farna.core.evidence_pack.manifest import RUN_RECORD_FILE, sha256_hex
from farna.core.evidence_pack.run_record import encode_run_record
from farna.core.evidence_pack.signing import public_key_pem_from_private
from farna.core.release_evidence.verify import verify_release_manifest
from farna.core.secret_patterns import SENSITIVE_VALUE_MASK
from farna.db.models.account import Account
from farna.db.models.check import Check
from farna.db.models.check_result import CheckResult
from farna.db.models.collection_install import CollectionInstall
from farna.db.models.library_primitive import LibraryPrimitive
from farna.db.models.licence_gate import LicenceGateWaiver
from farna.db.models.org_membership import OrgMembership
from farna.db.models.organisation import Organisation
from farna.db.models.pipeline import Pipeline
from farna.db.models.pipeline_snapshot import PipelineSnapshot
from farna.db.models.release_evidence import ReleaseEvidenceRecord
from farna.db.models.run import Run
from farna.db.models.run_binding_snapshot import RunBindingSnapshot
from farna.db.models.workspace import Workspace

pytestmark = pytest.mark.integration

_BASE_TIME = datetime(2026, 12, 5, 9, 0, 0, tzinfo=UTC)
_ENFORCED = {"seam": "ingestion_edge", "state": "enforced", "provenance": "attested", "reason": "1 ingestion-edge guardrail evaluated"}
_DEGRADED = {"seam": "node_output_edge", "state": "degraded", "provenance": "derived", "reason": "1 node-output guardrail bound but none evaluated"}
_NOT_APPLICABLE = {"seam": "runtime_loop", "state": "not_applicable", "provenance": "derived", "reason": "runtime does not expose a tool-event contract"}
_RAW_AUTHORIZATION = "Bearer ghp_00112233445566778899aabbccddeeff00112233"
_RAW_API_KEY = "sk-live-raw-binding-secret"


def _credential_snapshot_records() -> list[dict[str, object]]:
    records: list[dict[str, object]] = []
    for snapshot in build_slot_snapshots():
        record = snapshot.to_record()
        if snapshot.slot == "model_endpoint":
            record["binding_config"] = {
                **record["binding_config"],
                "model_backends": [
                    {
                        "model_backend_id": "release-backend-1",
                        "default_params": {
                            "headers": {"Authorization": _RAW_AUTHORIZATION},
                            "api_key": _RAW_API_KEY,
                        },
                    }
                ],
            }
        records.append(record)
    return records


async def _seed(db_engine: AsyncEngine) -> dict[str, uuid.UUID]:
    org_id = uuid.uuid4()
    account_id = uuid.uuid4()
    approver_account_id = uuid.uuid4()
    pipeline_id = uuid.uuid4()
    snapshot_id = uuid.uuid4()
    run_1 = uuid.uuid4()
    run_2 = uuid.uuid4()
    check_id = uuid.uuid4()
    install_id = uuid.uuid4()
    collection_id = uuid.uuid4()

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as session, session.begin():
        session.add(Organisation(id=org_id, name="Release Evidence Org", slug=f"release-{org_id.hex[:8]}"))
        session.add(Account(id=account_id, email="release-signer@example.com", display_name="Release Signer", kind="human", auth_provider="local", active=True))
        session.add(Account(id=approver_account_id, email="approver@example.com", display_name="Independent Approver", kind="human", auth_provider="local", active=True))
        await session.flush()
        session.add_all(
            [
                OrgMembership(organisation_id=org_id, account_id=account_id, role="admin"),
                OrgMembership(organisation_id=org_id, account_id=approver_account_id, role="admin"),
            ]
        )
        await session.flush()
        session.add(Pipeline(id=pipeline_id, organisation_id=org_id, name="Release Pipeline", account_id=account_id, workspace=Workspace(organisation_id=org_id, name=f"Workspace {uuid.uuid4().hex[:8]}")))
        await session.flush()
        session.add(
            PipelineSnapshot(
                id=snapshot_id,
                organisation_id=org_id,
                pipeline_id=pipeline_id,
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
        await session.flush()
        session.add_all(
            [
                Run(
                    id=run_1,
                    organisation_id=org_id,
                    pipeline_id=pipeline_id,
                    snapshot_id=snapshot_id,
                    trigger_type="manual",
                    status="complete",
                    run_number=1,
                    input_hash="b" * 64,
                    langgraph_thread_id=str(uuid.uuid4()),
                    created_at=_BASE_TIME,
                    started_at=_BASE_TIME + timedelta(seconds=5),
                    completed_at=_BASE_TIME + timedelta(minutes=4),
                    work_intact=True,
                    work_item_refs=[{"kind": "linear", "ref": "FAR-101", "source": "caller"}],
                    seam_coverage_json=[_ENFORCED, _DEGRADED, _NOT_APPLICABLE],
                    run_classification={"value": "delivered", "delivered_pr_urls": ["https://github.com/farnalabs/farna-control/pull/1"]},
                ),
                Run(
                    id=run_2,
                    organisation_id=org_id,
                    pipeline_id=pipeline_id,
                    snapshot_id=snapshot_id,
                    trigger_type="manual",
                    status="failed",
                    run_number=2,
                    input_hash="c" * 64,
                    langgraph_thread_id=str(uuid.uuid4()),
                    created_at=_BASE_TIME + timedelta(hours=1),
                    started_at=_BASE_TIME + timedelta(hours=1),
                    completed_at=_BASE_TIME + timedelta(hours=1, minutes=2),
                    work_item_refs=[{"kind": "linear", "ref": "FAR-102", "source": "caller"}],
                    seam_coverage_json=None,
                ),
            ]
        )
        session.add(Check(id=check_id, organisation_id=org_id, pipeline_id=pipeline_id, account_id=account_id, check_type="regex", config_json={}, version=1))
        await session.flush()
        session.add_all([RunBindingSnapshot(run_id=run_1, **record) for record in _credential_snapshot_records()])
        session.add_all(
            [
                CheckResult(id=uuid.uuid4(), organisation_id=org_id, run_id=run_1, check_id=check_id, passed=True, outcome="pass", score=1.0),
                CheckResult(id=uuid.uuid4(), organisation_id=org_id, run_id=run_2, check_id=check_id, passed=False, outcome="fail", score=0.0),
            ]
        )
        session.add(
            LibraryPrimitive(
                id=collection_id,
                organisation_id=org_id,
                source="local",
                primitive_type="library_collection",
                name="Release Collection",
                slug=f"release-collection-{collection_id.hex[:8]}",
                author="integration-suite",
                version="1.0",
                tags=[],
                content_json={},
            )
        )
        await session.flush()
        session.add(
            CollectionInstall(
                install_id=install_id,
                collection_id=collection_id,
                collection_version="1.0",
                organisation_id=org_id,
                status="installed",
                created_by=account_id,
            )
        )
        await session.flush()
        session.add(
            LicenceGateWaiver(
                id=uuid.uuid4(),
                baseline_id=None,
                collection_install_id=install_id,
                kind="waiver",
                finding_key="pkg:AGPL-3.0",
                package_name="pkg",
                licence="AGPL-3.0",
                severity="high",
                rule="copyleft",
                owner_account_id=account_id,
                owner_identity="release-signer@example.com",
                reason="reviewed at release",
                expires_at=_BASE_TIME + timedelta(days=30),
            )
        )

    return {"org_id": org_id, "run_1": run_1, "run_2": run_2}


def _make_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args: str, email: str = "release-signer@example.com") -> subprocess.CompletedProcess[str]:
        env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "Release Signer",
            "GIT_AUTHOR_EMAIL": email,
            "GIT_COMMITTER_NAME": "Release Signer",
            "GIT_COMMITTER_EMAIL": email,
        }
        return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, timeout=60, env=env)  # noqa: S603, S607 - fixed argv

    git("init")
    git("commit", "--allow-empty", "-m", "chore: baseline")
    git("tag", "v1.0.0")
    git("commit", "--allow-empty", "-m", "feat(FAR-101): add release evidence")
    git("commit", "--allow-empty", "-m", "fix(FAR-102): follow up", email="other@example.com")
    git("tag", "v1.1.0")
    return repo


def _service_env(db_url: str, private_pem: str) -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", "/tmp"),
        "LANG": "C.UTF-8",
        "DATABASE_URL": db_url,
        "SECRET_KEY": "a" * 32,
        "FERNET_KEY": "a" * 32,
        "FARNA_CONTROL_EVIDENCE_SIGNING_KEY": private_pem,
        "FARNA_CONTROL_EVIDENCE_EXPORTER_IDENTITY": "integration-suite",
    }


def _offline_env(tmp_dir: Path) -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": str(tmp_dir),
        "LANG": "C.UTF-8",
    }


def _cli() -> Path:
    cli = Path(sys.executable).parent / "farna-control"
    assert cli.exists()
    return cli


def _run_cli(args: list[str], *, env: dict[str, str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run([str(_cli()), *args], check=False, capture_output=True, text=True, env=env, cwd=str(cwd), timeout=180)  # noqa: S603 - trusted venv console script


_BUILD_ARGS = [
    "release-evidence",
    "build",
    "--from-ref",
    "v1.0.0",
    "--to-ref",
    "v1.1.0",
    "--signer",
    "Release Signer",
    "--signer-email",
    "release-signer@example.com",
    "--created-at",
    _BASE_TIME.isoformat(),
]


def _build_args(repo: Path, org_id: uuid.UUID, output: Path) -> list[str]:
    return [*_BUILD_ARGS, "--repo", str(repo), "--organisation-id", str(org_id), "--output", str(output)]


@pytest.mark.asyncio
async def test_real_release_range_produces_a_manifest_that_verifies_offline(
    db_url: str,
    db_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    seeded = await _seed(db_engine)
    repo = _make_repo(tmp_path)
    private_pem, _public_pem = generate_keypair()
    output = tmp_path / "release-evidence.zip"

    # 0. Segregation of duties: the author sign-off is refused under the
    # default policy, exits non-zero, writes no pack and records the refusal.
    refused = _run_cli(_build_args(repo, seeded["org_id"], output), env=_service_env(db_url, private_pem), cwd=tmp_path)
    assert refused.returncode == 1, refused.stdout + refused.stderr
    assert "sign-off refused (signer_is_author)" in refused.stdout + refused.stderr
    assert not output.exists()

    # 1. Under the server-configured second_approver policy an independent
    # second approver lets the author sign off and writes the signed pack.
    built = _run_cli(
        [*_build_args(repo, seeded["org_id"], output), "--second-approver", "Independent Approver", "--second-approver-email", "approver@example.com"],
        env={**_service_env(db_url, private_pem), "FARNA_CONTROL_RELEASE_SIGNOFF_POLICY": "second_approver"},
        cwd=tmp_path,
    )
    assert built.returncode == 0, built.stdout + built.stderr
    assert output.exists()
    with zipfile.ZipFile(output) as archive:
        members = {name: archive.read(name) for name in archive.namelist()}
    assert {"pack.json", "release-evidence.json", "audit-events.ndjson"} <= set(members)
    envelope = json.loads(members["release-evidence.json"])
    manifest = envelope["manifest"]

    # The real range and tickets.
    assert manifest["release"]["tickets"] == ["FAR-101", "FAR-102"]
    assert manifest["release"]["commit_count"] == 2
    # The real runs, referenced by the digest of the record inside their signed pack.
    run_ids = {run["run_id"] for run in manifest["runs"]}
    assert run_ids == {str(seeded["run_1"]), str(seeded["run_2"])}
    session_factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with session_factory() as session:
        run_1 = await session.get(Run, seeded["run_1"])
        assert run_1 is not None
        run_2 = await session.get(Run, seeded["run_2"])
        assert run_2 is not None
        expected_run_2_digest = sha256_hex(encode_run_record(run_2))
    # The run_1 digest must be the SHA-256 of the exact run-record.json bytes
    # the evidence pack signs — including the frozen binding snapshot (SNAP-02).
    app_factory = async_sessionmaker(db_engine, expire_on_commit=False, autobegin=False)
    with patch.object(audit_route, "_audit_session_factory", return_value=app_factory):
        extra_files = await audit_route._build_run_record_extra_files(MagicMock(), seeded["org_id"], seeded["run_1"])
    record_bytes = extra_files[RUN_RECORD_FILE]
    assert members[f"runs/{seeded['run_1']}/{RUN_RECORD_FILE}"] == record_bytes
    assert _RAW_AUTHORIZATION.encode() not in record_bytes
    assert _RAW_API_KEY.encode() not in record_bytes
    signed_record = json.loads(record_bytes)
    assert signed_record["binding_snapshot"]["schema_version"] == "1"
    model_slot = next(slot for slot in signed_record["binding_snapshot"]["slots"] if slot["slot"] == "model_endpoint")
    backend = model_slot["binding_config"]["model_backends"][0]
    assert backend["default_params"]["headers"]["Authorization"] == f"Bearer {SENSITIVE_VALUE_MASK}"
    assert backend["default_params"]["api_key"] == SENSITIVE_VALUE_MASK
    expected_digest = sha256_hex(record_bytes)
    run_1_ref = next(run for run in manifest["runs"] if run["run_id"] == str(seeded["run_1"]))
    assert run_1_ref["record_sha256"] == expected_digest
    async with db_engine.connect() as conn:
        stored_config = (
            await conn.execute(
                text("SELECT binding_config FROM run_binding_snapshots WHERE run_id = :rid AND slot = 'model_endpoint'"),
                {"rid": str(seeded["run_1"])},
            )
        ).scalar_one()
    stored_backend = stored_config["model_backends"][0]
    assert stored_backend["default_params"]["headers"]["Authorization"] == _RAW_AUTHORIZATION
    assert stored_backend["default_params"]["api_key"] == _RAW_API_KEY
    manifest_text = json.dumps(envelope)
    assert _RAW_AUTHORIZATION not in manifest_text
    assert _RAW_API_KEY not in manifest_text
    for content in members.values():
        assert _RAW_AUTHORIZATION.encode() not in content
        assert _RAW_API_KEY.encode() not in content
    run_2_ref = next(run for run in manifest["runs"] if run["run_id"] == str(seeded["run_2"]))
    assert run_2_ref["record_sha256"] == expected_run_2_digest
    # Negative evidence: real check outcomes, a skipped check and the waiver.
    evaluations = manifest["negative_evidence"]["evaluations"]
    assert evaluations["ran"] == 2
    assert evaluations["passed"] == 1
    assert evaluations["failed"] == 1
    skipped_names = {check["name"] for check in manifest["negative_evidence"]["skipped_checks"]}
    assert "node_output_edge" in skipped_names
    waivers = manifest["negative_evidence"]["waivers"]
    assert waivers[0]["owner_identity"] == "release-signer@example.com"
    assert waivers[0]["expired"] is False
    # The sign-off records authorship, the policy, the second approver and the
    # prior refused decision in its history.
    assert manifest["signoff"]["authored_in_window"] is True
    assert manifest["signoff"]["authored_refs"]
    assert manifest["signoff"]["policy"] == "second_approver"
    assert manifest["signoff"]["identity_assurance"] == "operator_declared"
    assert manifest["signoff"]["second_approver"]["identity"] == "Independent Approver"
    assert manifest["signoff"]["second_approver"]["emails"] == ["approver@example.com"]
    history = manifest["negative_evidence"]["signoff_history"]
    assert history[-1]["outcome"] == "refused"
    assert history[-1]["reason_code"] == "signer_is_author"
    # Both decisions are stored; the signed row carries the exact pack bytes.
    async with session_factory() as session:
        stored = (await session.execute(select(ReleaseEvidenceRecord.outcome, ReleaseEvidenceRecord.pack_zip).where(ReleaseEvidenceRecord.organisation_id == seeded["org_id"]))).all()
    outcomes = {row.outcome for row in stored}
    signed_pack = next(row.pack_zip for row in stored if row.outcome == "signed")
    assert outcomes == {"refused", "signed"}
    assert signed_pack == output.read_bytes()

    # 2. Verify offline: pack + published key only, no Farna service running.
    key_path = tmp_path / "verification-key.pem"
    key_path.write_text(public_key_pem_from_private(private_pem), encoding="utf-8")
    verified = _run_cli(["release-evidence", "verify", str(output), "--public-key", str(key_path)], env=_offline_env(tmp_path), cwd=tmp_path)
    assert verified.returncode == 0, verified.stdout + verified.stderr
    assert verified.stdout.splitlines()[0] == "VALID"
    # The contained manifest verifies on its own too.
    extracted = tmp_path / "release-evidence.json"
    extracted.write_bytes(members["release-evidence.json"])
    manifest_verified = _run_cli(["release-evidence", "verify", str(extracted), "--public-key", str(key_path)], env=_offline_env(tmp_path), cwd=tmp_path)
    assert manifest_verified.returncode == 0, manifest_verified.stdout + manifest_verified.stderr
    assert manifest_verified.stdout.splitlines()[0] == "VALID"

    # 3. Tamper the release pack — the offline verifier must fail.
    tampered = dict(members)
    tampered_envelope = json.loads(tampered["release-evidence.json"])
    tampered_envelope["manifest"]["release"]["tickets"] = ["FAR-999"]
    tampered["release-evidence.json"] = json.dumps(tampered_envelope).encode()
    tampered_path = tmp_path / "tampered-release-evidence.zip"
    with zipfile.ZipFile(tampered_path, "w") as archive:
        for name, content in tampered.items():
            archive.writestr(name, content)
    rejected = _run_cli(["release-evidence", "verify", str(tampered_path), "--public-key", str(key_path)], env=_offline_env(tmp_path), cwd=tmp_path)
    assert rejected.returncode == 1
    assert rejected.stdout.splitlines()[0] == "INVALID"


def test_verify_release_manifest_never_needs_a_settings_instance() -> None:
    """The pure verifier is importable and callable with no service configuration."""
    result = verify_release_manifest({"manifest": {"kind": "release-evidence", "manifest_version": "1"}, "signature": {}}, public_key_pem="not-a-key")
    assert result.valid is False
