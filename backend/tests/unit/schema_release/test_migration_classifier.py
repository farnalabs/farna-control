"""Tests for reusing the shipped migration-gate core (FAR-3138).

These run the REAL classifier against REAL migration files. They prove the reuse
is faithful in both directions and, critically, that the preflight does not
depend on the repository ``scripts/`` directory - the dependency that hid the
bug, because a repo-root run finds scripts even when an installed release does
not.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from farna.schema_release.migration_classifier import classify_migration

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
    assert "constraint" in impact.reason.lower()
    assert impact.revision == "0375_eval_collection_pins"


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


def test_a_broken_migration_is_reported_as_unresolved_not_additive(tmp_path: Path) -> None:
    broken = tmp_path / "9999_broken.py"
    broken.write_text("def upgrade():\n    raise RuntimeError('boom')\n", encoding="utf-8")
    impact = classify_migration(broken)
    assert impact.additive is False
    assert "unresolved" in impact.reason
    assert "could not execute upgrade()" in impact.reason


def test_the_shipped_core_cannot_be_imported_is_surfaced(monkeypatch: pytest.MonkeyPatch) -> None:
    import farna.schema_release.migration_classifier as classifier

    # Break the package import so the classifier's defensive path runs.
    monkeypatch.setitem(sys.modules, "farna.migration_gate", object())
    with pytest.raises(classifier.ClassifierUnavailableError):
        classifier.classify_migration(_path("0376_run_events"))


def test_classification_needs_no_repository_scripts(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The installed-release shape: no scripts/ on sys.path, none in the cwd.

    A plain repo-root import proves nothing (scripts is right there). This forces
    a fresh import of the shipped package from a working directory that has no
    ``scripts/`` and a ``sys.path`` with every ``scripts`` entry removed, then
    classifies a real migration.
    """
    import farna.migration_gate.stops as stops_module

    # The imported code must live in the shipped package, never under scripts/.
    assert "scripts" not in Path(stops_module.__file__).parts
    assert Path(stops_module.__file__).is_relative_to(REPO_ROOT / "backend" / "src" / "farna" / "migration_gate")

    monkeypatch.chdir(tmp_path)
    assert not (Path.cwd() / "scripts").exists()
    filtered = [entry for entry in sys.path if "scripts" not in Path(entry or ".").parts]
    monkeypatch.setattr(sys, "path", filtered)
    for name in [key for key in sys.modules if key == "farna.migration_gate" or key.startswith("farna.migration_gate.")]:
        monkeypatch.delitem(sys.modules, name)

    impact = classify_migration(_path("0375_eval_collection_pins"))
    assert impact.additive is False
    assert impact.revision == "0375_eval_collection_pins"
    assert "scripts" not in Path(sys.modules["farna.migration_gate.stops"].__file__).parts
