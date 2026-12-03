"""FAR-2935 — the licence gate migration attaches to the current chain.

Head-agnostic by design: the shared helper asserts exactly one head AND strict
linearity (no branch, merge, dangling parent, duplicate revision, orphan or
ghost), so this test does not pin a value that every later migration would have
to edit. The specific revision and its parent are asserted from the file itself.
"""

from __future__ import annotations

from pathlib import Path

from tests.unit.db._migration_graph import assert_single_linear_head, script_directory

_VERSIONS_DIR = Path(__file__).resolve().parents[3] / "src" / "farna" / "db" / "migrations" / "versions"


def test_licence_gate_migration_keeps_a_single_linear_head() -> None:
    head = assert_single_linear_head(script_directory())

    assert isinstance(head, str)
    assert head


def test_licence_gate_migration_declares_its_identity_and_parent() -> None:
    source = (_VERSIONS_DIR / "0373_licence_gate.py").read_text(encoding="utf-8")

    assert 'revision: str = "0373_licence_gate"' in source
    assert 'down_revision: str | None = "0372_collection_install_owner_team"' in source


def test_licence_gate_migration_creates_the_three_gate_tables() -> None:
    source = (_VERSIONS_DIR / "0373_licence_gate.py").read_text(encoding="utf-8")

    assert "licence_gate_baselines" in source
    assert "licence_gate_waivers" in source
    assert "licence_gate_verdicts" in source


def test_the_licence_gate_tables_are_registered_in_the_orm_metadata() -> None:
    import farna.db.models  # noqa: F401
    from farna.db.models.base import Base

    assert "licence_gate_baselines" in Base.metadata.tables
    assert "licence_gate_waivers" in Base.metadata.tables
    assert "licence_gate_verdicts" in Base.metadata.tables
