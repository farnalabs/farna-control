"""Unit tests for FAR-872 migration divergence guard.

Tests the ``migration_guard`` module: divergence detection when the DB has
applied revisions absent from the repo, and clean detection when all applied
revisions are present.
"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Self
from unittest.mock import MagicMock, patch

import pytest

from farna.db.migration_guard import (
    DivergenceCheckResult,
    _load_repo_revisions,
    check_migration_divergence,
)


class TestLoadRepoRevisions:
    """Loading revisions from the repo's migration tree."""

    def test_returns_set(self) -> None:
        revisions = _load_repo_revisions()
        assert isinstance(revisions, set)

    def test_contains_known_revision(self) -> None:
        """The repo's migration tree must contain at least one revision."""
        revisions = _load_repo_revisions()
        assert len(revisions) > 0


class _FakeWalk:
    """Minimal stand-in for an Alembic revision walk node."""

    def __init__(self, revision: str, down_revision: str | tuple[str, ...] | None = None) -> None:
        self.revision = revision
        self.down_revision = down_revision


class TestLoadRepoRevisionsEdgeCases:
    """FAR-872 fail-open + merge-tuple handling for the repo revision loader."""

    def test_merge_tuple_down_revisions_are_collected(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import farna.db.migration_guard as mg

        monkeypatch.setattr(mg, "_REPO_REVISIONS", None)
        walks = [
            _FakeWalk("0003", ("0001", "0002")),
            _FakeWalk("0001"),
        ]
        fake_script = MagicMock()
        fake_script.walk_revisions.return_value = walks
        with patch("alembic.script.ScriptDirectory.from_config", return_value=fake_script):
            revisions = _load_repo_revisions()
        assert revisions == {"0001", "0002", "0003"}

    def test_merge_tuple_with_empty_entry_skips_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import farna.db.migration_guard as mg

        monkeypatch.setattr(mg, "_REPO_REVISIONS", None)
        walks = [_FakeWalk("0003", ("0001", ""))]
        fake_script = MagicMock()
        fake_script.walk_revisions.return_value = walks
        with patch("alembic.script.ScriptDirectory.from_config", return_value=fake_script):
            revisions = _load_repo_revisions()
        assert revisions == {"0001", "0003"}

    def test_tree_load_failure_returns_empty_set(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import farna.db.migration_guard as mg

        monkeypatch.setattr(mg, "_REPO_REVISIONS", None)
        with patch("alembic.script.ScriptDirectory.from_config", side_effect=RuntimeError("boom")):
            assert not _load_repo_revisions()

    def test_empty_tree_load_returns_empty_and_stays_uncached(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import farna.db.migration_guard as mg

        monkeypatch.setattr(mg, "_REPO_REVISIONS", None)
        fake_script = MagicMock()
        fake_script.walk_revisions.return_value = []
        with patch("alembic.script.ScriptDirectory.from_config", return_value=fake_script):
            first = _load_repo_revisions()
            second = _load_repo_revisions()
        assert not first
        assert not second
        assert mg._REPO_REVISIONS is None
        assert fake_script.walk_revisions.call_count == 2

    def test_concurrent_cold_revision_loads_are_single_flight(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """FAR-3536: sibling readiness checks must not parse the migration tree
        concurrently — the second cold caller waits on the shared parse lock
        and then reads the populated cache instead of launching a second parse."""
        import farna.db.migration_guard as mg

        monkeypatch.setattr(mg, "_REPO_REVISIONS", None)
        entered = threading.Event()
        release = threading.Event()
        parse_calls: list[int] = []

        class _AttemptTrackingLock:
            def __init__(self) -> None:
                self._lock = threading.Lock()
                self.attempted = threading.Event()

            def __enter__(self) -> Self:
                self.attempted.set()
                self._lock.acquire()
                return self

            def __exit__(self, *exc: object) -> bool:
                self._lock.release()
                return False

        def _walk() -> list[_FakeWalk]:
            parse_calls.append(threading.get_ident())
            entered.set()
            assert release.wait(5.0)
            return [_FakeWalk("0001")]

        tracking = _AttemptTrackingLock()
        fake_script = MagicMock()
        fake_script.walk_revisions.side_effect = _walk
        results: list[set[str]] = []
        first = threading.Thread(target=lambda: results.append(_load_repo_revisions()))
        second = threading.Thread(target=lambda: results.append(_load_repo_revisions()))
        try:
            with (
                patch.object(mg, "MIGRATION_TREE_PARSE_LOCK", tracking),
                patch("alembic.script.ScriptDirectory.from_config", return_value=fake_script),
            ):
                first.start()
                assert entered.wait(5.0)
                tracking.attempted.clear()
                second.start()
                assert tracking.attempted.wait(5.0)
                assert len(parse_calls) == 1, "second cold caller started its own parse instead of waiting on the lock"
                release.set()
                first.join(timeout=5.0)
                second.join(timeout=5.0)
        finally:
            release.set()
            first.join(timeout=5.0)
            second.join(timeout=5.0)

        assert len(parse_calls) == 1
        assert fake_script.walk_revisions.call_count == 1
        assert results == [{"0001"}, {"0001"}]


class TestMigrationGuardReferences:
    """References to the readiness evaluation live in ``core.health``."""

    def test_lock_comment_points_at_core_health(self) -> None:
        """The FAR-3536 lock comment names ``core.health`` as the sibling parser
        and the module shares the process-wide parse lock."""
        import farna.core.health as health_module
        import farna.db.migration_guard as mg

        source = Path(mg.__file__).read_text(encoding="utf-8")
        assert "``core.health``" in source
        assert "api.routes.health" not in source
        assert health_module._REPO_HEADS_LOCK is mg.MIGRATION_TREE_PARSE_LOCK


class TestCheckMigrationDivergence:
    """Divergence check between DB and repo."""

    def test_clean_when_applied_subset_of_repo(self) -> None:
        """No divergence when all applied revisions exist in the repo."""
        fake_repo = {"0001", "0002", "0003"}
        with patch(
            "farna.db.migration_guard._load_repo_revisions",
            return_value=fake_repo,
        ):
            result = check_migration_divergence({"0001", "0002"})
        assert result.diverged is False
        assert not result.orphaned_revisions

    def test_diverged_when_applied_not_in_repo(self) -> None:
        """Divergence when DB has a revision the repo does not ship."""
        fake_repo = {"0001", "0002"}
        with patch(
            "farna.db.migration_guard._load_repo_revisions",
            return_value=fake_repo,
        ):
            result = check_migration_divergence({"0001", "0002", "0099"})
        assert result.diverged is True
        assert "0099" in result.orphaned_revisions
        assert "not present in the repo tree" in result.detail

    def test_clean_when_applied_matches_repo_exactly(self) -> None:
        """No divergence when applied exactly matches repo revisions."""
        fake_repo = {"0001", "0002"}
        with patch(
            "farna.db.migration_guard._load_repo_revisions",
            return_value=fake_repo,
        ):
            result = check_migration_divergence({"0001", "0002"})
        assert result.diverged is False

    def test_empty_applied_is_clean(self) -> None:
        """An empty DB (no applied revisions) is never diverged."""
        fake_repo = {"0001"}
        with patch(
            "farna.db.migration_guard._load_repo_revisions",
            return_value=fake_repo,
        ):
            result = check_migration_divergence(set())
        assert result.diverged is False

    def test_repo_load_failure_returns_clean(self) -> None:
        """When repo tree cannot be loaded, divergence check is skipped (fail-open)."""
        with patch(
            "farna.db.migration_guard._load_repo_revisions",
            return_value=set(),
        ):
            result = check_migration_divergence({"0001", "0099"})
        assert result.diverged is False
        assert "skipped" in result.detail

    def test_returns_typed_result(self) -> None:
        """Result is a DivergenceCheckResult dataclass."""
        fake_repo = {"0001"}
        with patch(
            "farna.db.migration_guard._load_repo_revisions",
            return_value=fake_repo,
        ):
            result = check_migration_divergence({"0001"})
        assert isinstance(result, DivergenceCheckResult)
        assert hasattr(result, "diverged")
        assert hasattr(result, "db_revisions")
        assert hasattr(result, "repo_revisions")
        assert hasattr(result, "orphaned_revisions")
        assert hasattr(result, "detail")

    def test_multiple_orphans_reported(self) -> None:
        """Multiple orphaned revisions are all reported."""
        fake_repo = {"0001"}
        with patch(
            "farna.db.migration_guard._load_repo_revisions",
            return_value=fake_repo,
        ):
            result = check_migration_divergence({"0001", "0098", "0099"})
        assert result.diverged is True
        assert result.orphaned_revisions == {"0098", "0099"}
