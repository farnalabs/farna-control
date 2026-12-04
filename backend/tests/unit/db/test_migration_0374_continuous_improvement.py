"""FAR-2939 — the continuous-improvement migration attaches to the current chain.

Head-agnostic on the helper (exactly one head, strict linearity) and explicit
about this migration's own identity and parent, so a later migration does not
have to edit this file.
"""

from __future__ import annotations

from pathlib import Path

from tests.unit.db._migration_graph import assert_single_linear_head, script_directory

_VERSIONS_DIR = Path(__file__).resolve().parents[3] / "src" / "farna" / "db" / "migrations" / "versions"


def test_continuous_improvement_migration_keeps_a_single_linear_head() -> None:
    head = assert_single_linear_head(script_directory())

    # Head-agnostic: the helper already asserts exactly one head and strict
    # linearity. Pinning the literal head here made every later migration edit
    # this file (the anti-pattern its docstring promises to avoid).
    assert isinstance(head, str)
    assert head


def test_migration_declares_identity_and_parent() -> None:
    source = (_VERSIONS_DIR / "0374_continuous_improvement.py").read_text(encoding="utf-8")

    assert 'revision: str = "0374_continuous_improvement"' in source
    assert 'down_revision: str | None = "0373_licence_gate"' in source


def test_migration_creates_both_tables_with_their_vocabularies() -> None:
    source = (_VERSIONS_DIR / "0374_continuous_improvement.py").read_text(encoding="utf-8")

    assert "continuous_improvement_findings" in source
    assert "continuous_improvement_coverage" in source
    assert "artefact_kind IN ('pull_request', 'issue')" in source
    assert "outcome IN ('found', 'nothing_found', 'duplicate_suppressed')" in source


def test_both_tables_are_registered_in_the_orm_metadata() -> None:
    import farna.db.models  # noqa: F401
    from farna.db.models.base import Base

    assert "continuous_improvement_findings" in Base.metadata.tables
    assert "continuous_improvement_coverage" in Base.metadata.tables
