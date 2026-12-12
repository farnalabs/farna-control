"""Unit tests for the release migration-tree reader (FAR-3138).

The Alembic wiring is exercised through a fake script directory so the failure
branches are covered deterministically; one test also walks the real tree to
prove the wiring itself resolves.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from farna.schema_release import schema_tree
from farna.schema_release.schema_tree import (
    SchemaTreeError,
    UnknownRevisionError,
    all_migrations,
    migrations_between,
    release_head,
)


class _Script:
    def __init__(self, revision: str, path: str) -> None:
        self.revision = revision
        self.path = path


class _FakeScriptDirectory:
    def __init__(
        self,
        *,
        head: str | None = "0377_head",
        iterate: list[_Script] | None = None,
        iterate_raises: Exception | None = None,
        walk: list[_Script] | None = None,
        walk_raises: Exception | None = None,
    ) -> None:
        self._head = head
        self._iterate = iterate or []
        self._iterate_raises = iterate_raises
        self._walk = walk or []
        self._walk_raises = walk_raises

    def get_current_head(self) -> str | None:
        return self._head

    def iterate_revisions(self, _head: str, _lower: str) -> list[_Script]:
        if self._iterate_raises is not None:
            raise self._iterate_raises
        return self._iterate

    def walk_revisions(self) -> list[_Script]:
        if self._walk_raises is not None:
            raise self._walk_raises
        return self._walk


def test_release_head_returns_the_head(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(schema_tree, "_script_directory", lambda: _FakeScriptDirectory(head="0377_head"))
    assert release_head() == "0377_head"


def test_release_head_without_a_head_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(schema_tree, "_script_directory", lambda: _FakeScriptDirectory(head=None))
    with pytest.raises(SchemaTreeError):
        release_head()


def test_script_directory_wraps_a_config_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    import farna.db.health_checks as health_checks

    monkeypatch.setattr(health_checks, "build_alembic_config", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    with pytest.raises(SchemaTreeError):
        schema_tree._script_directory()


def test_migrations_between_returns_apply_order(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeScriptDirectory(
        head="0377_head",
        iterate=[_Script("0377_head", "/m/0377.py"), _Script("0376_mid", "/m/0376.py")],
    )
    monkeypatch.setattr(schema_tree, "_script_directory", lambda: fake)
    result = migrations_between("0375_start")
    assert [script.revision for script in result] == ["0376_mid", "0377_head"]
    assert all(isinstance(script.path, Path) for script in result)


def test_migrations_between_without_a_head_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(schema_tree, "_script_directory", lambda: _FakeScriptDirectory(head=None))
    with pytest.raises(SchemaTreeError):
        migrations_between("0375_start")


def test_migrations_between_unknown_revision_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeScriptDirectory(head="0377_head", iterate_raises=KeyError("no such revision"))
    monkeypatch.setattr(schema_tree, "_script_directory", lambda: fake)
    with pytest.raises(UnknownRevisionError):
        migrations_between("0000_unknown")


def test_all_migrations_returns_apply_order(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeScriptDirectory(walk=[_Script("0377_head", "/m/0377.py"), _Script("0376_mid", "/m/0376.py")])
    monkeypatch.setattr(schema_tree, "_script_directory", lambda: fake)
    result = all_migrations()
    assert [script.revision for script in result] == ["0376_mid", "0377_head"]


def test_all_migrations_wraps_a_walk_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeScriptDirectory(walk_raises=RuntimeError("boom"))
    monkeypatch.setattr(schema_tree, "_script_directory", lambda: fake)
    with pytest.raises(SchemaTreeError):
        all_migrations()


def test_all_migrations_walks_the_real_tree() -> None:
    revisions = {script.revision for script in all_migrations()}
    assert release_head() in revisions
