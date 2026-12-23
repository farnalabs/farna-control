"""FAR-3496 — the login-lockout migration attaches to the current chain.

The shared helper asserts exactly one head and strict linearity; the identity
test pins the current revision and parent so a later renumber is explicit.
"""

from __future__ import annotations

import importlib
import importlib.util
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from alembic import op

from tests.unit.db._migration_graph import assert_single_linear_head, script_directory

_VERSIONS_DIR = Path(__file__).resolve().parents[3] / "src" / "farna" / "db" / "migrations" / "versions"
_MIGRATION_PATH = _VERSIONS_DIR / "0391_login_lockouts.py"


def _load_migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("migration_0391_login_lockouts", _MIGRATION_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_login_lockout_migration_keeps_a_single_linear_head() -> None:
    head = assert_single_linear_head(script_directory())
    assert isinstance(head, str)
    assert head


def test_login_lockout_migration_declares_its_identity_and_parent() -> None:
    source = (_VERSIONS_DIR / "0391_login_lockouts.py").read_text(encoding="utf-8")
    assert 'revision: str = "0391_login_lockouts"' in source
    assert 'down_revision: str | None = "0390_org_api_keys_revocation_reason"' in source


def test_login_lockout_migration_creates_the_table_and_grants_the_app_roles() -> None:
    source = (_VERSIONS_DIR / "0391_login_lockouts.py").read_text(encoding="utf-8")
    assert '_TABLE = "login_lockouts"' in source
    assert "op.create_table(" in source
    assert "ix_login_lockouts_last_failed_at" in source
    assert "farna_control_app" in source
    assert "farna_control_system" in source


def test_login_lockout_table_is_registered_without_organisation_scoping() -> None:
    importlib.import_module("farna.db.models")
    from farna.db.models.base import Base

    table = Base.metadata.tables["login_lockouts"]
    assert "email_hash" in table.c
    assert "organisation_id" not in table.c
    assert table.c["last_failed_at"].index is True


def test_login_lockout_migration_has_a_unique_revision_prefix() -> None:
    """Two batch PRs both originally used ``0390_*``; keep revision prefixes unique."""
    prefixes: dict[str, list[str]] = {}
    for path in sorted(_VERSIONS_DIR.glob("*.py")):
        if path.name.startswith("_"):
            continue
        prefixes.setdefault(path.stem[:4], []).append(path.name)
    duplicates = {prefix: names for prefix, names in prefixes.items() if len(names) > 1}
    assert duplicates == {}
    assert prefixes["0391"] == ["0391_login_lockouts.py"]


def test_upgrade_creates_the_table_index_and_role_grants(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_migration()
    calls: list[tuple[str, Any]] = []
    monkeypatch.setattr(op, "create_table", lambda name, *items, **kw: calls.append(("create_table", (name, items, kw))))
    monkeypatch.setattr(
        op,
        "create_index",
        lambda name, table, columns, **kw: calls.append(("create_index", (name, table, tuple(columns), kw))),
    )
    monkeypatch.setattr(op, "execute", lambda sql: calls.append(("execute", sql)))

    module.upgrade()

    create_table = [payload for kind, payload in calls if kind == "create_table"]
    assert len(create_table) == 1
    table_name, items, _kw = create_table[0]
    assert table_name == "login_lockouts"
    column_names = {item.name for item in items if hasattr(item, "name")}
    assert {"email_hash", "failure_count", "strike_count", "locked_until", "last_failed_at"} <= column_names
    assert len([payload for kind, payload in calls if kind == "create_index"]) == 1
    index_name, index_table, index_columns, _kw = next(payload for kind, payload in calls if kind == "create_index")
    assert (index_name, index_table, index_columns) == ("ix_login_lockouts_last_failed_at", "login_lockouts", ("last_failed_at",))
    grants = [payload for kind, payload in calls if kind == "execute"]
    assert len(grants) == 2
    for role in ("farna_control_app", "farna_control_system"):
        assert any(role in sql and "GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.login_lockouts" in sql for sql in grants)


def test_downgrade_drops_the_index_and_table(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_migration()
    calls: list[tuple[str, Any]] = []
    monkeypatch.setattr(op, "drop_index", lambda name, table_name=None: calls.append(("drop_index", (name, table_name))))
    monkeypatch.setattr(op, "drop_table", lambda name: calls.append(("drop_table", name)))

    module.downgrade()

    assert calls == [
        ("drop_index", ("ix_login_lockouts_last_failed_at", "login_lockouts")),
        ("drop_table", "login_lockouts"),
    ]
