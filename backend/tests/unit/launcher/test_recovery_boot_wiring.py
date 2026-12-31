"""Conformance pins for the install/upgrade/rollback recovery model.

The exhaustive model check in ``tests/architecture/test_install_upgrade_recovery_model.py``
proves the properties of the DECLARED recovery state machine. This module proves the
model is built on the REAL shipped boot files and constants:

* the production vocabulary and constants the model imports (no copies);
* the ordered boot path: alignment guard -> pre-upgrade snapshot -> migrate in
  the two entrypoints that can snapshot, with the Fly path the ONE pinned
  exclusion (S3);
* the installer's enforced pre-upgrade dump before the ``current`` swap, and the
  atomic temp-symlink rename (A1, A4, A5);
* the upgrade marker write before boot and the restore guidance still emitted
  on a failed boot (L3);
* retention and restore both refusing on the integrity predicates (S1, S4);
* the restore replay as one transaction and the ordered post-commit steps (A6, D4);
* ADR 072's report-and-skip alignment contract (S2 is the migration-ownership
  invariant, never a boot refusal);
* the bidirectional map between ``docs/architecture/install-upgrade-recovery-model.md``
  and these tests.

The design record is ``docs/architecture/install-upgrade-recovery-model.md``.
"""

from __future__ import annotations

import ast
import inspect
import json
import re
from pathlib import Path
from typing import Final

import pytest

import farna.cli.main as cli_main
from farna.cli import backup as backup_module
from farna.db import alignment
from farna.launcher import entry as entry_module
from farna.launcher import restore as restore_protocol
from farna.launcher import supervisor as supervisor_module
from farna.launcher import upgrade
from tests.architecture import install_recovery_model as m

_REPO_ROOT: Final[Path] = Path(__file__).resolve().parents[4]
_DOC: Final[Path] = _REPO_ROOT / "docs" / "architecture" / "install-upgrade-recovery-model.md"
_MODEL_TEST: Final[Path] = _REPO_ROOT / "backend" / "tests" / "architecture" / "test_install_upgrade_recovery_model.py"
_WIRING_TEST: Final[Path] = _REPO_ROOT / "backend" / "tests" / "unit" / "launcher" / "test_recovery_boot_wiring.py"

_BACKEND_ENTRYPOINT: Final[Path] = _REPO_ROOT / "backend" / "entrypoint.sh"
_SUPERVISOR_ENTRYPOINT: Final[Path] = _REPO_ROOT / "deploy" / "supervisor" / "entrypoint.sh"
_FLY_ENTRYPOINT: Final[Path] = _REPO_ROOT / "deploy" / "fly" / "entrypoint.sh"
_FLY_RELEASE: Final[Path] = _REPO_ROOT / "deploy" / "fly" / "release.sh"
_INSTALL_SH: Final[Path] = _REPO_ROOT / "scripts" / "install.sh"


def _executable_lines(text: str) -> list[str]:
    """Non-comment, non-blank lines (comments name the excluded commands too)."""
    return [line.strip() for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")]


def _first_index(lines: list[str], needle: str, *, start: int = 0) -> int:
    for index in range(start, len(lines)):
        if needle in lines[index]:
            return index
    raise AssertionError(f"line containing {needle!r} not found")


def _python_test_names(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return {node.name for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name.startswith("test_")}


# ---------------------------------------------------------------------------
# 1. Vocabulary and constants imported from production.
# ---------------------------------------------------------------------------
def test_vocabulary_and_constants_are_imported_from_production() -> None:
    assert m.MARKER_FILENAME == upgrade.UPGRADE_MARKER_FILENAME
    assert upgrade.UPGRADE_MARKER_FILENAME == "upgrade.json"
    assert m.MARKER_SCHEMA_VERSION == upgrade.UPGRADE_MARKER_SCHEMA_VERSION
    assert upgrade.UPGRADE_MARKER_SCHEMA_VERSION == 1
    assert m.SNAPSHOT_DIR_PREFIX == upgrade.SNAPSHOT_PREFIX
    assert upgrade.SNAPSHOT_PREFIX == "pre-upgrade-dump-"
    assert m.SNAPSHOT_MANIFEST == upgrade.SNAPSHOT_MANIFEST_NAME
    assert upgrade.SNAPSHOT_MANIFEST_NAME == "manifest.json"
    assert m.SNAPSHOT_IN_PROGRESS == upgrade.SNAPSHOT_IN_PROGRESS_NAME
    assert upgrade.SNAPSHOT_IN_PROGRESS_NAME == ".in-progress"
    assert m.RETENTION_RETAIN == upgrade.RETENTION_COUNT
    assert upgrade.RETENTION_COUNT == 2
    assert m.ALIGNMENT_STATE_AHEAD == alignment.STATE_AHEAD
    assert alignment.STATE_AHEAD == "ahead"
    assert m.ALIGNMENT_STATE_OK == alignment.STATE_OK
    assert alignment.STATE_OK == "ok"
    assert m.ALIGNMENT_EXIT_DATABASE_AHEAD == alignment.EXIT_DATABASE_AHEAD
    assert alignment.EXIT_DATABASE_AHEAD == 78
    assert m.MODES == ("native", "orchestrator", "fly_gap")
    assert frozenset({m.MODE_FLY_GAP}) == m.FLY_GAP_EXCLUSION
    assert m.POST_COMMIT_STEPS == (
        "checkpoint_reinsertion",
        "credential_reencryption",
        "posture_rerun",
        "data_dir_adoption",
    )
    assert restore_protocol.POST_COMMIT_STEPS == m.POST_COMMIT_STEPS
    assert m.RESTORE_MARKER_FILENAME == restore_protocol.RESTORE_MARKER_FILENAME
    assert restore_protocol.RESTORE_MARKER_FILENAME == "restore.json"
    assert m.RESTORE_MARKER_SCHEMA_VERSION == restore_protocol.RESTORE_MARKER_SCHEMA_VERSION
    assert restore_protocol.RESTORE_MARKER_SCHEMA_VERSION == 1
    assert frozenset({"replaying", "post_commit", "completed"}) == m.RESTORE_MARKER_PHASES
    assert m.RESTORE_COMMIT_SENTINEL_TABLE == restore_protocol.RESTORE_COMMIT_SENTINEL_TABLE
    assert restore_protocol.RESTORE_COMMIT_SENTINEL_TABLE == "_farna_restore_commit"
    assert restore_protocol.SCHEMA_PIN_FILENAME == "schema-pin.json"
    assert restore_protocol.SCHEMA_PIN_SCHEMA_VERSION == 1
    assert restore_protocol.SCHEMA_PIN_STATE_PINNED == "pinned"
    assert restore_protocol.SCHEMA_PIN_STATE_CLEARED == "cleared"
    assert alignment.STATE_PIN_REFUSED == "pin_refused"
    assert alignment.EXIT_SCHEMA_PIN_REFUSED == 77
    assert alignment.FORWARD_UPGRADE_COMMAND == "farna-control upgrade forward"


# ---------------------------------------------------------------------------
# 2. Order: guard -> snapshot -> migrate, with the Fly gap the pinned exclusion.
# ---------------------------------------------------------------------------
def _assert_guard_snapshot_migrate(path: Path) -> None:
    lines = _executable_lines(path.read_text(encoding="utf-8"))
    guard = _first_index(lines, "farna.db.alignment --report")
    snapshot = _first_index(lines, "farna.launcher.upgrade")
    migrate = _first_index(lines, "alembic upgrade heads")
    assert guard < snapshot < migrate, f"{path} must run alignment guard, then snapshot, then migrate"
    guarded_block = _first_index(lines, 'if [ "$SKIP_MIGRATION" -eq 0 ]')
    assert guarded_block < snapshot < migrate, f"{path} must take the snapshot inside the SKIP_MIGRATION guard"
    text = path.read_text(encoding="utf-8")
    assert "FARNA_CONTROL_SNAPSHOT_DIR" in text
    assert "DATABASE_ADMIN_URL" in text
    assert "DATABASE_ADMIN_URL:-$DATABASE_URL" not in text


def test_guard_before_snapshot_before_migrate_in_both_capable_entrypoints() -> None:
    _assert_guard_snapshot_migrate(_BACKEND_ENTRYPOINT)
    _assert_guard_snapshot_migrate(_SUPERVISOR_ENTRYPOINT)


def test_the_fly_gap_is_the_only_excluded_migration_path() -> None:
    """S3's Fly exclusion is declared once and matches the shipped Fly scripts."""
    assert frozenset({m.MODE_FLY_GAP}) == m.FLY_GAP_EXCLUSION
    for path in (_FLY_ENTRYPOINT, _FLY_RELEASE):
        text = path.read_text(encoding="utf-8")
        assert "farna.launcher.upgrade" not in text, f"{path} must not call the snapshot helper"
    assert "alembic upgrade" in _FLY_RELEASE.read_text(encoding="utf-8"), "the Fly release command still migrates (without a snapshot, now gated)"
    assert "farna.db.alignment" in _FLY_ENTRYPOINT.read_text(encoding="utf-8")
    assert "farna.db.alignment" in _FLY_RELEASE.read_text(encoding="utf-8")
    fly_boot_executable = "\n".join(line for line in _FLY_ENTRYPOINT.read_text(encoding="utf-8").splitlines() if not line.lstrip().startswith("#"))
    assert "alembic upgrade" not in fly_boot_executable, "the Fly boot entrypoint must not migrate"
    assert "farna.launcher.backup_gate" in _FLY_RELEASE.read_text(encoding="utf-8"), "the Fly release command must run the shared backup acknowledgement gate"


# ---------------------------------------------------------------------------
# 3. Shipped boot-file ordering (A1, A4, A5) and the marker write / guidance.
# ---------------------------------------------------------------------------
def test_a1_before_dump_the_upgrade_has_mutated_nothing() -> None:
    """A1: preflight/dump precedes every destructive step in perform_upgrade."""
    source = inspect.getsource(upgrade.perform_upgrade)
    preflight = source.index("_run_upgrade_preflight(")
    stop = source.index("stop_running_stack(data_dir)")
    move = source.index("_move_into_place(")
    swap = source.index("atomic_symlink_swap(")
    marker = source.index("write_upgrade_marker(")
    boot = source.index("boot_runner(")
    assert preflight < marker < stop < move < swap < boot
    assert "_run_upgrade_preflight" in source


def test_a4_stop_precedes_the_swap_and_leaves_old_release_current() -> None:
    """A4: stop_running_stack precedes the swap primitive, which targets install_root/current."""
    source = inspect.getsource(upgrade.perform_upgrade)
    stop = source.index("stop_running_stack(data_dir)")
    swap = source.index("atomic_symlink_swap(")
    assert stop < swap
    assert 'install_root / "current"' in source[swap : swap + 200]
    mode_after_stop = m.MODE_NATIVE
    build = m.explore_upgrade(m.VARIANT_SHIPPED)
    after_stop = [state for state in build.states if state.phase == m.PHASE_AFTER_STOP and state.mode == mode_after_stop]
    assert after_stop
    for state in after_stop:
        assert state.current == m.RELEASE_OLD
    recoveries = [edge for edge in build.edges if edge[0].phase == m.PHASE_AFTER_STOP and edge[1] == m.ACTION_RESTART_OLD_RELEASE]
    assert recoveries
    for src, _action, dst in recoveries:
        assert dst.current == m.RELEASE_OLD
        assert dst.schema == src.schema


def test_a5_atomic_swap_is_a_rename_that_leaves_old_or_new() -> None:
    """A5: atomic_symlink_swap builds a temp symlink then renames it over current."""
    source = inspect.getsource(upgrade.atomic_symlink_swap)
    assert "sweep_symlink_temps(link_path)" in source
    assert "temp_link.symlink_to(target_value)" in source
    assert "temp_link.replace(link_path)" in source
    assert "link_path.unlink(" not in source
    assert "temp_link.unlink()" in source
    build = m.explore_upgrade(m.VARIANT_SHIPPED)
    mid_swap = [state for state in build.states if state.phase == m.PHASE_MID_SWAP]
    assert {state.current for state in mid_swap} == {m.RELEASE_OLD, m.RELEASE_NEW}


def test_a6_restore_replay_is_one_transaction() -> None:
    """A6: psql -1 replays the schema reset and dump atomically."""
    source = inspect.getsource(backup_module._run_psql)
    lines = [line.strip() for line in source.splitlines()]
    assert '"-1",' in lines
    assert '"-X",' in lines
    assert '"-v",' in lines
    assert '"ON_ERROR_STOP=1",' in lines
    assert '"-c",' in lines
    assert '"-f",' in lines
    reset_index = source.index("_REPLAY_SCHEMA_RESET_SQL")
    psql_file = source.index('"-f",')
    assert reset_index < psql_file


def test_install_script_dumps_before_it_swaps_current() -> None:
    """The installer's enforced dump precedes the versioned-dir/current swap (A1/A4)."""
    lines = _executable_lines(_INSTALL_SH.read_text(encoding="utf-8"))
    dump_call = next(index for index, line in enumerate(lines) if line == "run_pre_upgrade_dump")
    temp_link = _first_index(lines, 'ln -sfn "versions/${VERSION_NUM}" "${INSTALL_ROOT}/.current.new.$$"')
    rename = _first_index(lines, 'mv -Tf "${INSTALL_ROOT}/.current.new.$$" "${INSTALL_ROOT}/current"')
    assert dump_call < temp_link < rename
    text = _INSTALL_SH.read_text(encoding="utf-8")
    assert "no binary swap was made" in text
    assert "--skip-backup" in text
    assert "SKIP_BACKUP=1" in text
    assert 'if [[ "${SKIP_BACKUP}" -eq 1 ]]; then' in text
    assert "Upgrade snapshot requirement satisfied" in text


def test_upgrade_marker_is_written_before_boot_with_the_decision_keys(tmp_path: Path) -> None:
    """The marker write the decisions build on: exact keys, written before boot."""
    marker_path = upgrade.write_upgrade_marker(
        tmp_path,
        previous_version="1.0.0",
        version="2.0.0",
        pre_upgrade_snapshot=tmp_path / "snapshot",
        upgraded_at=1234567890.0,
        install_root=tmp_path / "install",
    )
    assert marker_path.name == m.MARKER_FILENAME
    marker = json.loads(marker_path.read_text(encoding="utf-8"))
    assert set(marker) == m.MARKER_KEYS
    assert marker["schema_version"] == m.MARKER_SCHEMA_VERSION
    assert marker["previous_version"] == "1.0.0"
    assert marker["target_version"] == "2.0.0"
    assert marker["pre_upgrade_snapshot"] == str(tmp_path / "snapshot")
    assert marker["install_root"] == str(tmp_path / "install")
    assert marker["fallback_boot_consumed"] is False
    source = inspect.getsource(upgrade.perform_upgrade)
    assert source.index("write_upgrade_marker(") < source.index("boot_runner(")
    assert m.MARKER_FILENAME == "upgrade.json"
    assert supervisor_module.read_upgrade_marker(marker_path) == marker
    assert supervisor_module.UPGRADE_MARKER_FILENAME == m.MARKER_FILENAME


def test_upgrade_marker_transitions_from_intent_to_committed_to_acknowledged(tmp_path: Path) -> None:
    marker_path = upgrade.write_upgrade_marker(
        tmp_path,
        previous_version="1.0.0",
        version="2.0.0",
        pre_upgrade_snapshot=tmp_path / "snapshot",
        upgraded_at=1234567890.0,
    )
    assert json.loads(marker_path.read_text(encoding="utf-8"))["state"] == "intent"
    upgrade.update_upgrade_marker(tmp_path, state="committed")
    assert json.loads(marker_path.read_text(encoding="utf-8"))["state"] == "committed"
    upgrade.acknowledge_upgrade_failure(tmp_path)
    assert json.loads(marker_path.read_text(encoding="utf-8"))["state"] == "acknowledged"
    with pytest.raises(upgrade.UpgradeError, match="invalid upgrade marker state"):
        upgrade.update_upgrade_marker(tmp_path, state="bogus")
    with pytest.raises(upgrade.UpgradeError, match="cannot update missing upgrade marker"):
        upgrade.update_upgrade_marker(tmp_path / "missing", state="committed")
    with pytest.raises(upgrade.UpgradeError, match="invalid upgrade marker state"):
        upgrade.write_upgrade_marker(
            tmp_path,
            previous_version="1.0.0",
            version="2.0.0",
            pre_upgrade_snapshot=None,
            upgraded_at=1234567890.0,
            state="bogus",
        )


def test_restore_guidance_is_still_emitted_on_a_failed_boot(tmp_path: Path) -> None:
    """L3: a failed upgrade boot prints the exact manual restore command."""
    snapshot = tmp_path / "pre-upgrade-dump-2.0.0-20261213"
    data_dir = tmp_path / "data"
    with_snapshot = upgrade.restore_guidance(
        snapshot=snapshot,
        previous_version="1.0.0",
        install_root=tmp_path / "root",
        data_dir=data_dir,
    )
    assert "NO automatic restore" in with_snapshot
    assert f"farna-control restore {snapshot} --data-dir {data_dir} --yes" in with_snapshot
    assert "--db-url" not in with_snapshot
    without_snapshot = upgrade.restore_guidance(
        snapshot=None,
        previous_version="1.0.0",
        install_root=tmp_path / "root",
        data_dir=data_dir,
    )
    assert "re-points `current`" in without_snapshot
    assert "ln -sfn versions/1.0.0" in without_snapshot
    assert "DATABASE IS NOT RESTORED" in without_snapshot
    source = inspect.getsource(upgrade.perform_upgrade)
    assert "except UpgradeError as exc:" in source
    assert "restore_guidance(" in source
    assert source.index("boot_runner(") < source.index("restore_guidance(")


# ---------------------------------------------------------------------------
# 4. Snapshot integrity, retention and --skip-backup conformance.
# ---------------------------------------------------------------------------
def test_s1_s4_retention_and_restore_share_the_integrity_and_current_schema_rules() -> None:
    intact_newest_first = inspect.getsource(upgrade._intact_newest_first)
    prune_locked = inspect.getsource(upgrade._prune_snapshots_locked)
    keep_set = inspect.getsource(upgrade._retention_keep_set)
    require_snapshot = inspect.getsource(upgrade._require_existing_snapshot)
    assert "snapshot_is_intact(entry)" in intact_newest_first
    assert "snapshot_is_intact(entry)" in prune_locked
    assert "snapshot_in_progress(entry)" in prune_locked
    assert "shutil.rmtree(entry" in prune_locked
    assert "if current_heads:" in keep_set
    assert "_records_schema_state(_recorded_heads(entry), current_heads)" in keep_set
    assert "snapshot_is_intact(entry)" in require_snapshot
    assert "_records_schema_state(recorded, current_heads)" in require_snapshot
    preflight = inspect.getsource(upgrade._run_upgrade_preflight)
    assert "_require_existing_snapshot(data_dir, current_heads=db_heads)" in preflight
    assert upgrade.RETENTION_COUNT == m.RETENTION_RETAIN


def test_restore_rejects_a_missing_or_corrupt_dump_before_it_wipes() -> None:
    validate = inspect.getsource(backup_module._validate_dump_integrity)
    assert "_DB_SQL_FILE" in validate
    assert "file_checksums" in validate
    assert "assert_plain_dump_complete" in validate
    assert "Refusing to restore" in validate
    verify = inspect.getsource(backup_module._verify_file_checksums)
    assert "_file_checksum(file_path)" in verify
    assert "Checksum mismatch" in verify


# ---------------------------------------------------------------------------
# 5. Restore post-commit ordering (D4).
# ---------------------------------------------------------------------------
def test_d4_restore_post_commit_steps_are_ordered_after_the_replay_commit() -> None:
    run_restore = inspect.getsource(backup_module._run_restore)
    replay = run_restore.index("_restore_cluster(opts, manifest, raw_url, keys, marker_id=marker_id)")
    posture = run_restore.index("_ensure_restore_posture(admin_url, app_url, restore_url=raw_url)")
    adopt = run_restore.index("_restore_data_dir(opts, manifest)")
    assert replay < posture < adopt
    restore_cluster = inspect.getsource(backup_module._restore_cluster)
    replay_commit = restore_cluster.index("_run_psql(raw_url, db_sql, commit_marker_id=marker_id)")
    checkpoints = restore_cluster.index("_restore_checkpoint_json_exports(backup_dir, raw_url)")
    credential_step = restore_cluster.index("_re_encrypt_credentials_if_needed")
    assert replay_commit < checkpoints < credential_step
    exports = inspect.getsource(backup_module._restore_checkpoint_json_exports)
    assert exports.index("_restore_checkpoint_blobs_sync") < exports.index("_restore_checkpoints_sync")
    assert exports.index("_restore_checkpoints_sync") < exports.index("_restore_checkpoint_writes_sync")
    credential = inspect.getsource(backup_module._re_encrypt_credentials_if_needed)
    assert "fernet_key_hash" in credential
    assert "previous_fernet_key" in credential
    assert len(m.POST_COMMIT_STEPS) == 4


def test_d4_restore_marker_is_written_before_the_replay_commit_and_updated_after() -> None:
    """D4: ``replaying`` BEFORE the replay commit, ``post_commit`` right after it."""
    run_restore = inspect.getsource(backup_module._run_restore)
    begin = run_restore.index("_begin_restore_protocol(")
    replay = run_restore.index("_restore_cluster(opts, manifest, raw_url, keys, marker_id=marker_id)")
    posture_mark = run_restore.index('_mark_restore_step(data_dir, "posture_rerun")')
    adopt_mark = run_restore.index('_mark_restore_step(data_dir, "data_dir_adoption")')
    assert begin < replay < posture_mark < adopt_mark
    restore_cluster = inspect.getsource(backup_module._restore_cluster)
    replay_commit = restore_cluster.index("_run_psql(raw_url, db_sql, commit_marker_id=marker_id)")
    committed = restore_cluster.index("_mark_restore_committed(opts.data_dir)")
    checkpoint_step = restore_cluster.index('_mark_restore_step(opts.data_dir, "checkpoint_reinsertion")')
    credential_step = restore_cluster.index('_mark_restore_step(opts.data_dir, "credential_reencryption")')
    assert replay_commit < committed < checkpoint_step < credential_step
    begin_source = inspect.getsource(backup_module._begin_restore_protocol)
    assert "restore_protocol.begin_restore(" in begin_source
    assert "RESTORE_PHASE_REPLAYING" in inspect.getsource(restore_protocol.begin_restore)
    assert "RESTORE_PHASE_POST_COMMIT" in inspect.getsource(restore_protocol.mark_replay_committed)


def test_d4_the_launcher_start_completes_a_pending_restore_before_loading_state() -> None:
    """D4: the next ``start`` finishes the remaining steps instead of refusing."""
    foreground = inspect.getsource(entry_module._run_foreground)
    complete = foreground.index("_complete_pending_restore_before_boot(data_dir, effective_bin_dir)")
    secrets = foreground.index("secrets_file.load_or_create(data_dir / SECRETS_FILENAME)")
    state = foreground.index("_load_or_init_state(data_dir, secrets, state_module)")
    assert complete < secrets < state
    hook = inspect.getsource(entry_module._complete_pending_restore_before_boot)
    assert "restore_is_pending(data_dir)" in hook
    assert "complete_pending_restore(data_dir, bin_dir=bin_dir)" in hook
    resume = inspect.getsource(backup_module.complete_pending_restore)
    assert "restore_protocol.load_restore_marker(data_dir)" in resume
    assert "RESTORE_PHASE_REPLAYING" in resume
    assert '_restore_commit_recorded(raw_url, marker["marker_id"])' in resume
    assert "restore_protocol.pending_steps(marker)" in resume
    assert "restore_protocol.discard_restore_marker(data_dir)" in resume
    step_runner = inspect.getsource(backup_module._run_restore_protocol_step)
    for step_name in m.POST_COMMIT_STEPS:
        assert f'"{step_name}"' in step_runner, f"the resume step runner does not handle {step_name}"
    assert "_restore_checkpoint_json_exports" in step_runner
    assert "_resume_credential_reencryption" in step_runner
    assert "_ensure_restore_posture" in step_runner
    assert "_adopt_launcher_files" in step_runner


def test_d4_the_replay_transaction_carries_the_commit_sentinel_when_resumable() -> None:
    """Only a data-dir restore arms the marker, and its replay writes the sentinel."""
    source = inspect.getsource(backup_module._run_psql)
    assert "restore_commit_sentinel_sql(commit_marker_id)" in source
    sentinel_sql = restore_protocol.restore_commit_sentinel_sql("a" * 32)
    assert restore_protocol.RESTORE_COMMIT_SENTINEL_TABLE in sentinel_sql
    assert f"INSERT INTO public.{restore_protocol.RESTORE_COMMIT_SENTINEL_TABLE}" in sentinel_sql
    assert "'" + "a" * 32 + "'" in sentinel_sql
    with pytest.raises(restore_protocol.RestoreProtocolError, match="invalid restore marker id"):
        restore_protocol.restore_commit_sentinel_sql("not-a-marker-id")
    begin_source = inspect.getsource(backup_module._begin_restore_protocol)
    assert "if opts.data_dir is None:" in begin_source
    assert "return None" in begin_source


def test_d4_status_surfaces_the_recorded_restore_state() -> None:
    """A pending restore (and a mixed-key state) is visible in ``farna-control status``."""
    status_source = inspect.getsource(supervisor_module.collect_status)
    assert "_apply_restore_protocol_status(data_dir, status)" in status_source
    apply_source = inspect.getsource(supervisor_module._apply_restore_protocol_status)
    assert "restore_status(data_dir)" in apply_source
    assert 'status["restore"]' in apply_source
    restore_status_source = inspect.getsource(restore_protocol.restore_status)
    assert "mixed_key_pending" in restore_status_source
    for secret_field in ("previous_fernet_key", "db_url", "app_url"):
        assert f'"{secret_field}":' not in restore_status_source


# ---------------------------------------------------------------------------
# 6. ADR 072 alignment contract: S2 is migration ownership, not a boot refusal.
# ---------------------------------------------------------------------------
def test_s2_alignment_guard_reports_skew_and_skips_the_migration_it_does_not_own() -> None:
    """ADR 072: a release serves against an ahead database and skips its migration."""
    source = inspect.getsource(alignment.ensure_release_aligned)
    assert "never refuses on skew" in source
    assert "_log.warning" in source
    assert "raise DatabaseAheadError" not in source
    missing = alignment.evaluate_alignment(None)
    assert missing.state == m.ALIGNMENT_STATE_OK
    assert missing.readable is False
    assert alignment.EXIT_DATABASE_AHEAD == m.ALIGNMENT_EXIT_DATABASE_AHEAD
    for path in (_BACKEND_ENTRYPOINT, _SUPERVISOR_ENTRYPOINT, _FLY_ENTRYPOINT, _FLY_RELEASE):
        text = path.read_text(encoding="utf-8")
        assert "ahead" in text.lower()
        assert "farna.db.alignment --report" in text
    for path in (_BACKEND_ENTRYPOINT, _SUPERVISOR_ENTRYPOINT, _FLY_RELEASE):
        assert "SKIP MIGRATION" in path.read_text(encoding="utf-8")
    assert "Migrations skipped" in _FLY_ENTRYPOINT.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# 7. D5 post-restore schema pin: recorded by restore, refused by boot, cleared
#    only by an explicit forward upgrade.
# ---------------------------------------------------------------------------
def test_d5_restore_pin_vocabulary_and_refusal_state_are_shipped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """D5: the pin record is written by restore, read by boot, cleared only explicitly."""
    head = alignment.release_head()
    assert head is not None
    older = next(revision for revision in sorted(alignment.release_revision_ids()) if revision != head)
    archive = tmp_path / "archive"
    archive.mkdir()
    (archive / "database.sql").write_bytes(b"-- dump\n")
    data_dir = tmp_path / "data"
    restore_protocol.begin_restore(
        data_dir,
        backup_dir=archive,
        marker_id="a" * 32,
        previous_fernet_key=None,
        db_url="postgresql://owner@localhost/db",
        admin_url="postgresql://owner@localhost/db",
        app_url="postgresql://app@localhost/db",
        reencryption_required=False,
        target_fernet_key_hash="target-hash",
    )
    monkeypatch.setattr(restore_protocol, "restored_database_revision", lambda _url: older)
    restore_protocol.mark_replay_committed(data_dir)
    pin = restore_protocol.load_schema_pin(data_dir)
    assert pin is not None
    assert pin["state"] == restore_protocol.SCHEMA_PIN_STATE_PINNED
    assert pin["pinned_revision"] == older

    with pytest.raises(entry_module.SchemaPinRefusedError, match="SCHEMA PIN REFUSED"):
        entry_module._assert_schema_pin_allows_start(data_dir)
    assert restore_protocol.schema_pin_path(data_dir).is_file()

    assert upgrade.clear_restore_schema_pin(data_dir, reason="explicit forward upgrade") is True
    assert restore_protocol.load_schema_pin(data_dir) is None
    assert entry_module._assert_schema_pin_allows_start(data_dir) is None


def test_d5_a_boot_cannot_clear_the_pin_and_only_forward_upgrade_clears_it() -> None:
    """D5 conformance: no boot code clears the pin; explicit upgrade paths do."""
    entry_source = Path(entry_module.__file__).read_text(encoding="utf-8")
    start_source = inspect.getsource(cli_main.start.callback)
    native_source = inspect.getsource(cli_main.upgrade_native.callback)
    boot_sources = (entry_source, start_source, native_source)
    for source in boot_sources:
        assert "clear_schema_pin" not in source
        assert "clear_restore_schema_pin" not in source
    forward_source = inspect.getsource(cli_main.upgrade_forward.callback)
    assert "clear_restore_schema_pin(" in forward_source
    assert forward_source.index("clear_restore_schema_pin(") < forward_source.index("run_start(")
    perform_source = inspect.getsource(upgrade.perform_upgrade)
    assert perform_source.index("clear_restore_schema_pin(") < perform_source.index("write_upgrade_marker(")
    assert perform_source.index("clear_restore_schema_pin(") < perform_source.index("boot_runner(")
    assert "_assert_schema_pin_allows_start" in start_source
    assert start_source.index("_assert_schema_pin_allows_start(resolved_dir)") < start_source.index("ctx.exit(0)")
    foreground_source = inspect.getsource(entry_module._run_foreground)
    resume_at = foreground_source.index("_complete_pending_restore_before_boot(")
    recheck_at = foreground_source.index("_assert_schema_pin_allows_start(data_dir)", resume_at)
    secrets_at = foreground_source.index("secrets_file.load_or_create(", resume_at)
    assert resume_at < recheck_at < secrets_at


# ---------------------------------------------------------------------------
# 8. The bidirectional doc map and the assumption test references.
# ---------------------------------------------------------------------------
def _resolve_assumption_test(reference: str) -> tuple[Path, str]:
    file_name, test_name = reference.split("::", 1)
    if file_name == _MODEL_TEST.name:
        return _MODEL_TEST, test_name
    if file_name == _WIRING_TEST.name:
        return _WIRING_TEST, test_name
    raise AssertionError(f"assumption test {reference} does not resolve to the model or wiring test module")


def test_every_assumption_maps_to_a_real_test() -> None:
    for assumption in m.ASSUMPTIONS:
        path, test_name = _resolve_assumption_test(assumption.test)
        assert test_name in _python_test_names(path), f"{assumption.id} names missing test {test_name}"


def test_doc_maps_every_property_decision_cell_and_assumption() -> None:
    text = _DOC.read_text(encoding="utf-8")
    for property_id in ("S1", "S2", "S3", "S4", "S5", "S6", "L1", "L2", "L3"):
        assert property_id in text, f"design record does not name property {property_id}"
    for decision_id in m.DECISION_IDS:
        assert decision_id in text, f"design record does not name decision {decision_id}"
    for cell in m.CELLS:
        assert cell.id in text, f"design record does not name cell {cell.id}"
    for assumption in m.ASSUMPTIONS:
        assert assumption.id in text, f"design record does not name assumption {assumption.id}"
    for name in m.VARIANTS:
        assert name in text, f"design record does not name variant {name}"
    test_names = _python_test_names(_MODEL_TEST) | _python_test_names(_WIRING_TEST)
    referenced = set(re.findall(r"\btest_[a-z0-9_]+\b(?![.\w])", text))
    assert referenced, "design record references no test"
    missing = referenced - test_names
    assert not missing, f"design record references tests that do not exist: {sorted(missing)}"
    assert "undecided set is empty" in text.lower() or "undecided set: empty" in text.lower()


def test_the_wiring_file_pins_the_shipped_mechanisms_named_in_the_doc() -> None:
    """Every shipped file the model's conformance map names is read by this module."""
    text = _DOC.read_text(encoding="utf-8")
    for relative in (
        "backend/entrypoint.sh",
        "deploy/supervisor/entrypoint.sh",
        "deploy/fly/entrypoint.sh",
        "deploy/fly/release.sh",
        "scripts/install.sh",
        "backend/src/farna/launcher/upgrade.py",
        "backend/src/farna/launcher/restore.py",
        "backend/src/farna/launcher/entry.py",
        "backend/src/farna/launcher/service.py",
        "backend/src/farna/cli/main.py",
        "backend/src/farna/cli/backup.py",
        "backend/src/farna/db/alignment.py",
    ):
        assert relative in text, f"design record omits the shipped file {relative}"
        assert (_REPO_ROOT / relative).is_file(), f"design record names a missing file {relative}"
