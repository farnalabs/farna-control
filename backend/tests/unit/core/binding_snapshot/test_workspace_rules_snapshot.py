"""Run snapshot records the workspace rules compiled artefact digest (RULES-02)."""

from __future__ import annotations

from farna.binding_snapshot.build import build_slot_snapshots


def test_run_snapshot_records_compiled_rules_digest() -> None:
    digest = "sha256:" + "c" * 64
    snapshots = build_slot_snapshots(compiled_rules_digest=digest)

    rules = next(snapshot for snapshot in snapshots if snapshot.slot == "rules_projection")
    assert rules.binding_config["compiled_artefact_digest"] == digest


def test_run_snapshot_records_null_digest_when_no_workspace_rules_exist() -> None:
    snapshots = build_slot_snapshots()

    rules = next(snapshot for snapshot in snapshots if snapshot.slot == "rules_projection")
    assert rules.binding_config["compiled_artefact_digest"] is None
