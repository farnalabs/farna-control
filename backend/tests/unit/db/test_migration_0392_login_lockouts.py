"""FAR-3496 — the login-lockout migration attaches to the current chain.

Head-agnostic: the shared helper asserts exactly one head and strict linearity,
so this file does not pin the numeric head that later migrations move.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest
from alembic import op

from tests.unit.db._migration_graph import assert_single_linear_head, script_directory

_VERSIONS_DIR = Path(__file__).resolve().parents[3] / "src" / "farna" / "db" / "migrations" / "versions"
_MIGRATION_PATH = _VERSIONS_DIR / "0392_login_lockouts.py"


def _load_migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("migration_0392_login_lockouts", _MIGRATION_PATH)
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
    source = (_VERSIONS_DIR / "0392_login_lockouts.py").read_text(encoding="utf-8")
    assert 'revision: str = "0392_login_lockouts"' in source
    assert 'down_revision: str | None = "0391_scim_deleted_at"' in source


def test_login_lockout_migration_creates_the_table_and_grants_the_app_roles() -> None:
    source = (_VERSIONS_DIR / "0392_login_lockouts.py").read_text(encoding="utf-8")
    assert '_TABLE = "login_lockouts"' in source
    assert "op.create_table(" in source
    assert "ix_login_lockouts_last_failed_at" in source
    assert "farna_control_app" in source
    assert "farna_control_system" in source


def test_login_lockout_table_is_registered_without_organisation_scoping() -> None:
    import farna.db.models  # noqa: F401
    from farna.db.models.base import Base

    table = Base.metadata.tables["login_lockouts"]
    assert "email_hash" in table.c
    assert "organisation_id" not in table.c
    assert table.c["last_failed_at"].index is True


def test_login_lockout_migration_upgrade_and_downgrade(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_migration()
    calls: list[tuple[object, ...]] = []
    monkeypatch.setattr(op, "create_table", lambda table, *columns, **kwargs: calls.append(("create_table", table, columns)))
    monkeypatch.setattr(op, "create_index", lambda name, table, columns: calls.append(("create_index", name, table, tuple(columns))))
    monkeypatch.setattr(op, "execute", lambda statement: calls.append(("execute", statement)))
    monkeypatch.setattr(op, "drop_index", lambda name, table_name=None: calls.append(("drop_index", name, table_name)))
    monkeypatch.setattr(op, "drop_table", lambda table: calls.append(("drop_table", table)))

    module.upgrade()
    module.downgrade()

    assert calls[0][0:2] == ("create_table", "login_lockouts")
    assert calls[1] == ("create_index", "ix_login_lockouts_last_failed_at", "login_lockouts", ("last_failed_at",))
    assert [call[0] for call in calls[2:]] == ["execute", "execute", "drop_index", "drop_table"]
    assert calls[-2:] == [("drop_index", "ix_login_lockouts_last_failed_at", "login_lockouts"), ("drop_table", "login_lockouts")]
