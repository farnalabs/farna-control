"""Tests for reusing the migration gate to label migrations (FAR-3138).

These run the REAL classifier against REAL migration files in this release's
tree. They prove the reuse is faithful in both directions: a genuine
non-additive migration (a recorded stop) is surfaced with its reason, a purely
additive one is not labelled, and the annotation-only raw-SQL false positive the
release-stop generator explicitly excludes is not mislabelled as non-additive.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from farna.schema_release.migration_classifier import classify_migration
from farna.schema_release.record import RELEASE_STOPS

REPO_ROOT = Path(__file__).resolve().parents[4]
VERSIONS = REPO_ROOT / "backend" / "src" / "farna" / "db" / "migrations" / "versions"


def _path(stem: str) -> Path:
    path = VERSIONS / f"{stem}.py"
    assert path.is_file(), f"expected migration file {path}"
    return path


def test_a_genuine_non_additive_migration_is_surfaced_with_its_reason() -> None:
    impact = classify_migration(_path("0375_eval_collection_pins"))
    assert impact.additive is False
    assert impact.reason
    # 0375 is a real recorded stop; its kind and reason come from the same rule.
    recorded = {stop.migration: stop for stop in RELEASE_STOPS}
    assert "0375_eval_collection_pins" in recorded
    assert "constraint" in impact.reason.lower()


def test_an_additive_migration_is_not_labelled_non_additive() -> None:
    impact = classify_migration(_path("0376_run_events"))
    assert impact.additive is True
    assert not impact.reason


def test_annotation_only_raw_sql_is_not_mislabelled_as_non_additive() -> None:
    # 0373 contains only unannotated raw SQL with no contraction token - the
    # false-positive class the release-stop generator excludes. It must be
    # additive here too, or this preflight would disagree with the record.
    impact = classify_migration(_path("0373_licence_gate"))
    assert impact.additive is True
    assert not impact.reason


def test_a_recorded_drop_table_stop_reports_the_drop_reason() -> None:
    impact = classify_migration(_path("0355_drop_library_sync_state"))
    assert impact.additive is False
    assert "drop" in impact.reason.lower()


def test_candidate_script_dirs_honours_the_env_override(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from farna.schema_release import migration_classifier

    gate = tmp_path / "migration_gate.py"
    monkeypatch.setenv("FARNA_CONTROL_MIGRATION_GATE", str(gate))
    dirs = migration_classifier._candidate_script_dirs()
    assert tmp_path in dirs


def test_load_module_rejects_an_unbuildable_spec(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from farna.schema_release import migration_classifier

    monkeypatch.setattr(migration_classifier.importlib.util, "spec_from_file_location", lambda *a, **k: None)
    with pytest.raises(migration_classifier.ClassifierUnavailableError):
        migration_classifier._load_module(tmp_path / "x.py", "unbuildable")


def test_load_module_wraps_an_import_failure(tmp_path: Path) -> None:
    from farna.schema_release import migration_classifier

    broken = tmp_path / "broken.py"
    broken.write_text("raise RuntimeError('boom')\n", encoding="utf-8")
    with pytest.raises(migration_classifier.ClassifierUnavailableError):
        migration_classifier._load_module(broken, "broken_classifier")


def test_generator_module_raises_when_the_scripts_are_absent(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from farna.schema_release import migration_classifier

    monkeypatch.setattr(migration_classifier, "_cached_generator", None)
    monkeypatch.setattr(migration_classifier, "_candidate_script_dirs", lambda: [tmp_path])
    with pytest.raises(migration_classifier.ClassifierUnavailableError):
        migration_classifier._generator_module()


def test_a_gate_execution_failure_is_reported_as_non_additive(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from farna.schema_release import migration_classifier

    class _FailingGate:
        @staticmethod
        def _run_upgrade(_path: Path) -> tuple[str, list[object]]:
            raise RuntimeError("boom")

    class _FakeGenerator:
        GATE = _FailingGate()

    monkeypatch.setattr(migration_classifier, "_generator_module", lambda: _FakeGenerator())
    impact = migration_classifier.classify_migration(tmp_path / "weird.py")
    assert impact.additive is False
    assert "could not execute upgrade()" in impact.reason
