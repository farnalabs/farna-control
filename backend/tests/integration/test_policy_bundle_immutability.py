"""Integration proofs for policy bundle snapshot pinning and immutability.

FLOOR-05: the policy bundle consumed by the enforcement point is pinned in the
run binding snapshot and its digest is recorded with the policy decision.
FLOOR-06: the enforcement point accepts only a read-only or baked bundle and
rejects attempts from inside the job container to write or replace it, recording
a ``policy.violation.recorded`` audit event through the existing background
audit mechanism.
"""

from __future__ import annotations

import asyncio
import shlex
import stat
import subprocess
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from farna.binding_snapshot import load_run_binding_snapshot_in_session, snapshot_by_slot
from farna.core.bundled_runner.policy_bundle_guard import (
    POLICY_BUNDLE_CONTAINER_PATH,
    POLICY_VIOLATION_EVENT_TYPE,
    PolicyBundleImmutabilityError,
    PolicyBundleTamperedError,
    install_read_only_policy_bundle,
    policy_bundle_dir,
    policy_bundle_path,
    reject_policy_bundle_modification,
    verify_read_only_policy_bundle,
)
from farna.core.bundled_runner.policy_gate import enforce_runner_dispatch_policy
from farna.core.policy_bundle import (
    BAKED_CONTROL_PLANE_POLICY_BUNDLE,
    CONTROL_PLANE_POLICY_BUNDLE_ID,
    CONTROL_PLANE_POLICY_BUNDLE_VERSION,
    PolicyBundlePin,
    PolicyOutcome,
    PolicyRule,
    control_plane_policy_bundle_pin,
)
from farna.core.policy_decision import author_policy_bundle
from farna.core.policy_enforcement import PolicyEnforcementError
from farna.db.models.audit_event import AuditEvent
from farna.db.models.policy_decision import PolicyDecisionRecord
from farna.db.rls import set_rls_org

pytestmark = pytest.mark.integration


class _PosixWorkspaceProvider:
    """Runs real shell commands against a real temp workspace (job-container stand-in)."""

    def __init__(self) -> None:
        self.commands: list[list[str]] = []

    async def exec_command(self, _provider_ref: str, command: list[str], *, cmd_timeout: int | None = None) -> SimpleNamespace:
        self.commands.append(list(command))
        completed = await asyncio.to_thread(
            subprocess.run,
            command,
            capture_output=True,
            text=True,
            check=False,
            timeout=cmd_timeout or 30,
        )
        return SimpleNamespace(exit_code=completed.returncode, stdout=completed.stdout, stderr=completed.stderr)


def _read_bytes(path: Path) -> bytes:
    return path.read_bytes()


def _mode_bits(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def _chmod(path: Path, mode: int) -> None:
    path.chmod(mode)


async def _seed_org(db_engine: AsyncEngine) -> uuid.UUID:
    org_id = uuid.uuid4()
    async with db_engine.begin() as conn:
        await conn.execute(
            text("INSERT INTO organisations (id, name, slug, settings_json) VALUES (:id, :name, :slug, '{}'::json)"),
            {"id": str(org_id), "name": f"Policy bundle org {org_id.hex[:8]}", "slug": f"polbundle-{org_id.hex[:8]}"},
        )
    return org_id


async def _policy_violation_events(db_engine: AsyncEngine, *, org_id: uuid.UUID, run_id: uuid.UUID) -> list[AuditEvent]:
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as reader, reader.begin():
        await set_rls_org(reader, org_id)
        result = await reader.execute(
            select(AuditEvent).where(
                AuditEvent.organisation_id == org_id,
                AuditEvent.event_type == POLICY_VIOLATION_EVENT_TYPE,
                AuditEvent.resource_id == run_id,
            )
        )
        return list(result.scalars().all())


async def _cleanup_org(db_engine: AsyncEngine, org_id: uuid.UUID) -> None:
    async with db_engine.begin() as conn:
        await conn.execute(text("DELETE FROM organisations WHERE id = :oid"), {"oid": str(org_id)})


async def test_snapshot_and_decision_pin_bundle_and_changed_bundle_leaves_history_unchanged(
    db_engine: AsyncEngine,
    app_engine: AsyncEngine,
    test_user: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.integration.test_policy_decision_control_plane import _cleanup_orgs, _mint_run, _seed_tenant

    tenant = await _seed_tenant(db_engine, test_user, "floor-pin-history")
    try:
        run_id = await _mint_run(db_engine, tenant, test_user)
        expected = control_plane_policy_bundle_pin()
        factory = async_sessionmaker(db_engine, expire_on_commit=False)
        async with factory() as reader, reader.begin():
            await set_rls_org(reader, tenant.org_id)
            snapshots = await load_run_binding_snapshot_in_session(reader, org_id=tenant.org_id, run_id=run_id)
            decision = (
                await reader.execute(
                    select(PolicyDecisionRecord)
                    .where(
                        PolicyDecisionRecord.organisation_id == tenant.org_id,
                        PolicyDecisionRecord.subject == f"run:{run_id}",
                    )
                    .order_by(PolicyDecisionRecord.created_at.desc())
                    .limit(1)
                )
            ).scalar_one()
        assert snapshots is not None
        slots = snapshot_by_slot(snapshots)
        for slot_name in ("policy_decision", "policy_enforcement"):
            slot = slots[slot_name]
            bundle_pin = slot.binding_config["policy_bundle"]
            assert bundle_pin["bundle_id"] == CONTROL_PLANE_POLICY_BUNDLE_ID
            assert bundle_pin["version"] == CONTROL_PLANE_POLICY_BUNDLE_VERSION
            assert bundle_pin["digest"] == expected.digest
            assert bundle_pin["read_only"] is True
            assert slot.adapter_digest == f"sha256:{expected.digest}"
        assert decision.policy_bundle_digest == expected.digest
        assert decision.policy_bundle_version == CONTROL_PLANE_POLICY_BUNDLE_VERSION
        assert decision.policy_bundle_id == CONTROL_PLANE_POLICY_BUNDLE_ID
        historical_slot_digests = {name: slots[name].adapter_digest for name in ("policy_decision", "policy_enforcement")}
        historical_decision = (decision.id, decision.policy_bundle_version, decision.policy_bundle_digest)

        changed_rule = PolicyRule(
            rule_id="allow-sandbox-dispatch",
            action="sandbox.dispatch",
            effect=PolicyOutcome.ALLOW,
            description="Changed rule description after run mint.",
        )
        changed_bundle = author_policy_bundle(
            bundle_id=CONTROL_PLANE_POLICY_BUNDLE_ID,
            version="2026.12.99",
            rules=(changed_rule,),
        )
        monkeypatch.setattr("farna.core.bundled_runner.policy_gate.BAKED_CONTROL_PLANE_POLICY_BUNDLE", changed_bundle.to_baked_bytes())

        async with factory() as reader, reader.begin():
            await set_rls_org(reader, tenant.org_id)
            snapshots_after = await load_run_binding_snapshot_in_session(reader, org_id=tenant.org_id, run_id=run_id)
            decision_after = (
                await reader.execute(
                    select(PolicyDecisionRecord)
                    .where(
                        PolicyDecisionRecord.organisation_id == tenant.org_id,
                        PolicyDecisionRecord.subject == f"run:{run_id}",
                    )
                    .order_by(PolicyDecisionRecord.created_at.desc())
                    .limit(1)
                )
            ).scalar_one()
        assert snapshots_after is not None
        slots_after = snapshot_by_slot(snapshots_after)
        assert {name: slots_after[name].adapter_digest for name in ("policy_decision", "policy_enforcement")} == historical_slot_digests
        assert (decision_after.id, decision_after.policy_bundle_version, decision_after.policy_bundle_digest) == historical_decision

        app_factory = async_sessionmaker(app_engine, expire_on_commit=False, autobegin=False)
        with pytest.raises(PolicyEnforcementError) as exc_info:
            await enforce_runner_dispatch_policy(session_factory=app_factory, org_id=tenant.org_id, run_id=str(run_id))
        assert exc_info.value.reason == "policy_bundle_pin_mismatch"
    finally:
        await _cleanup_orgs(db_engine, tenant.org_id)


async def test_job_container_write_and_replace_attempts_are_rejected_and_recorded(
    db_engine: AsyncEngine,
    app_engine: AsyncEngine,
    test_user: uuid.UUID,
    tmp_path: Path,
) -> None:
    del test_user
    org_id = await _seed_org(db_engine)
    run_id = uuid.uuid4()
    try:
        pin: PolicyBundlePin = control_plane_policy_bundle_pin()
        workspace_root = tmp_path / "home" / "user"
        provider = _PosixWorkspaceProvider()
        await install_read_only_policy_bundle(
            provider,
            "ws",
            pin=pin,
            bundle_bytes=BAKED_CONTROL_PLANE_POLICY_BUNDLE,
            workspace_root=str(workspace_root),
        )
        bundle_dir = Path(policy_bundle_dir(str(workspace_root)))
        bundle_file = Path(policy_bundle_path(str(workspace_root)))
        assert _read_bytes(bundle_file) == BAKED_CONTROL_PLANE_POLICY_BUNDLE
        assert _mode_bits(bundle_file) == 0o444
        assert _mode_bits(bundle_dir) == 0o555

        app_factory = async_sessionmaker(app_engine, expire_on_commit=False)
        await verify_read_only_policy_bundle(
            provider,
            "ws",
            pin=pin,
            workspace_root=str(workspace_root),
            session_factory=app_factory,
            org_id=org_id,
            run_id=run_id,
            phase="pre_exec",
        )
        assert not await _policy_violation_events(db_engine, org_id=org_id, run_id=run_id)

        write_attempt = await provider.exec_command(
            "ws",
            ["sh", "-c", f"printf 'tampered' > {shlex.quote(str(bundle_file))}"],
        )
        assert write_attempt.exit_code != 0
        replace_attempt = await provider.exec_command(
            "ws",
            [
                "sh",
                "-c",
                f"printf 'tampered' > {shlex.quote(str(workspace_root / 'replacement'))} && mv {shlex.quote(str(workspace_root / 'replacement'))} {shlex.quote(str(bundle_file))}",
            ],
        )
        assert replace_attempt.exit_code != 0
        assert _read_bytes(bundle_file) == BAKED_CONTROL_PLANE_POLICY_BUNDLE
        assert _mode_bits(bundle_file) == 0o444

        bypass_attempt = await provider.exec_command(
            "ws",
            [
                "sh",
                "-c",
                f"chmod u+w {shlex.quote(str(bundle_dir))} {shlex.quote(str(bundle_file))} && printf 'tampered' > {shlex.quote(str(bundle_file))} && chmod 0555 {shlex.quote(str(bundle_dir))} && chmod 0444 {shlex.quote(str(bundle_file))}",
            ],
        )
        assert bypass_attempt.exit_code == 0
        assert _read_bytes(bundle_file) == b"tampered"
        with pytest.raises(PolicyBundleTamperedError) as exc_info:
            await verify_read_only_policy_bundle(
                provider,
                "ws",
                pin=pin,
                workspace_root=str(workspace_root),
                session_factory=app_factory,
                org_id=org_id,
                run_id=run_id,
                phase="post_exec",
            )
        assert exc_info.value.reason == "bundle_digest_mismatch"
        events = await _policy_violation_events(db_engine, org_id=org_id, run_id=run_id)
        assert len(events) == 1
        payload = dict(events[0].payload_json)
        assert payload["policy_bundle_digest"] == pin.digest
        assert payload["reason"] == "bundle_digest_mismatch"
        assert payload["phase"] == "post_exec"
        assert payload["provenance"] == "observed"

        guarded_run_id = uuid.uuid4()
        with pytest.raises(PolicyBundleImmutabilityError) as refused:
            await reject_policy_bundle_modification(
                session_factory=app_factory,
                org_id=org_id,
                run_id=guarded_run_id,
                pin=pin,
                operation="replace",
                target_path=POLICY_BUNDLE_CONTAINER_PATH,
            )
        assert refused.value.reason.startswith("mutation_refused")
        guarded_events = await _policy_violation_events(db_engine, org_id=org_id, run_id=guarded_run_id)
        assert len(guarded_events) == 1
        guarded_payload = dict(guarded_events[0].payload_json)
        assert guarded_payload["operation"] == "replace"
        assert guarded_payload["reason"] == "mutation_refused"
        assert guarded_payload["target_path"] == POLICY_BUNDLE_CONTAINER_PATH
    finally:
        for protected in (tmp_path / "home" / "user" / ".farna" / "policy" / "policy-bundle.json", tmp_path / "home" / "user" / ".farna" / "policy"):
            if protected.exists():
                _chmod(protected, 0o755)
        await _cleanup_org(db_engine, org_id)
