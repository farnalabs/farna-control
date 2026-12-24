"""FAR-3496 — the login-lockout migration attaches to the current chain.

Head-agnostic: the shared helper asserts exactly one head and strict linearity,
so this file does not pin the numeric head that later migrations move.
"""

from __future__ import annotations

from pathlib import Path

from tests.unit.db._migration_graph import assert_single_linear_head, script_directory

_VERSIONS_DIR = Path(__file__).resolve().parents[3] / "src" / "farna" / "db" / "migrations" / "versions"


def test_login_lockout_migration_keeps_a_single_linear_head() -> None:
    head = assert_single_linear_head(script_directory())
    assert isinstance(head, str)
    assert head


def test_login_lockout_migration_declares_its_identity_and_parent() -> None:
    source = (_VERSIONS_DIR / "0393_login_lockouts.py").read_text(encoding="utf-8")
    assert 'revision: str = "0393_login_lockouts"' in source
    assert 'down_revision: str | None = "0392_agent_catalogue_source"' in source


def test_login_lockout_migration_runs_when_upgrading_from_previous_heads() -> None:
    script = script_directory()
    for prior_head in ("0391_scim_deleted_at", "0392_agent_catalogue_source"):
        pending = [revision.revision for revision in script.iterate_revisions("head", prior_head)]
        assert "0393_login_lockouts" in pending


def test_login_lockout_migration_does_not_rewire_the_scim_migration() -> None:
    source = (_VERSIONS_DIR / "0391_scim_deleted_at.py").read_text(encoding="utf-8")
    assert 'down_revision: str | None = "0390_org_api_keys_revocation_reason"' in source


def test_login_lockout_migration_creates_the_table_and_grants_the_app_roles() -> None:
    source = (_VERSIONS_DIR / "0393_login_lockouts.py").read_text(encoding="utf-8")
    assert '_TABLE = "login_lockouts"' in source
    assert "op.create_table(" in source
    assert "ix_login_lockouts_last_failed_at" in source
    assert "if not _table_exists():" in source
    assert "farna_control_app" in source
    assert "farna_control_system" in source


def test_login_lockout_table_is_registered_without_organisation_scoping() -> None:
    import farna.db.models  # noqa: F401
    from farna.db.models.base import Base

    table = Base.metadata.tables["login_lockouts"]
    assert "email_hash" in table.c
    assert "organisation_id" not in table.c
    assert table.c["last_failed_at"].index is True
