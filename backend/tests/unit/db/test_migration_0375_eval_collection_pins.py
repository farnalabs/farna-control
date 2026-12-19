"""FAR-2971 — the ``eval`` primitive type is admitted by the SHIPPED CHECK.

The SQL assertion here executes the migration's own predicate against a real
database engine, so it proves the migration widened the CHECK, not merely that
the ORM model declares the new value. (The ORM is pinned separately; a model
change with no migration would keep the constraint rejecting the value.)

Note: migration 0375 is a SHIPPED, immutable revision. It admits the historical
``eval`` primitive type. The Eval->Check rename (ADR 075, migration 0386) moves
the *current* value to ``check`` via a data update plus a CHECK swap on top of
this one; 0375 itself is never edited. The final test therefore pins the
CURRENT model vocabulary (``check``) rather than 0375's historical predicate.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError

_VERSIONS_DIR = Path(__file__).resolve().parents[3] / "src" / "farna" / "db" / "migrations" / "versions"
_MIGRATION_PATH = _VERSIONS_DIR / "0375_eval_collection_pins.py"


def _load_migration() -> Any:
    spec = importlib.util.spec_from_file_location("migration_0375_eval_collection_pins", _MIGRATION_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_migration_declares_identity_and_parent() -> None:
    source = _MIGRATION_PATH.read_text(encoding="utf-8")

    assert 'revision: str = "0375_eval_collection_pins"' in source
    assert 'down_revision: str | None = "0374_continuous_improvement"' in source


def test_migration_widens_the_library_primitives_type_check() -> None:
    source = _MIGRATION_PATH.read_text(encoding="utf-8")

    # The one CHECK that enumerates primitive_type (baseline 0350) is replaced,
    # not shadowed by a new constraint name.
    assert '_CHECK_CONSTRAINT_NAME = "ck_library_primitives_type"' in source
    assert "op.drop_constraint(_CHECK_CONSTRAINT_NAME" in source
    assert "op.create_check_constraint(_CHECK_CONSTRAINT_NAME" in source


def _assert_predicate(predicate: str, *, accepted: str, rejected: str) -> None:
    """Run the migration's predicate in a real SQLite CHECK and probe both sides."""
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        conn.exec_driver_sql(f"CREATE TABLE primitive_types_probe (primitive_type TEXT NOT NULL CONSTRAINT ck_probe CHECK ({predicate}))")
        conn.exec_driver_sql("INSERT INTO primitive_types_probe (primitive_type) VALUES (?)", (accepted,))
    with pytest.raises(IntegrityError), engine.begin() as conn:
        conn.exec_driver_sql("INSERT INTO primitive_types_probe (primitive_type) VALUES (?)", (rejected,))
    engine.dispose()


def test_widened_check_accepts_eval_at_the_database() -> None:
    migration = _load_migration()

    _assert_predicate(migration.WIDENED_TYPE_CHECK, accepted="eval", rejected="not_a_primitive_type")


def test_previous_check_rejected_eval_so_the_migration_is_what_widened_it() -> None:
    migration = _load_migration()

    _assert_predicate(migration.PREVIOUS_TYPE_CHECK, accepted="schema", rejected="eval")


def test_current_model_uses_check_and_not_eval() -> None:
    """The logical ORM vocabulary is ``check`` (ADR 075); R1 stores ``eval``."""
    from farna.core.library_service.primitive_types import PRIMITIVE_TYPES
    from farna.db.models.library_primitive import LibraryPrimitive

    assert "check" in PRIMITIVE_TYPES
    assert "eval" not in PRIMITIVE_TYPES
    constraints = [c for c in LibraryPrimitive.__table__.constraints if getattr(c, "name", None) == "ck_library_primitives_type"]
    assert len(constraints) == 1
    model_sql = str(constraints[0].sqltext)

    for primitive_type in ("schema", "agent", "workflow", "pipeline_template", "library_collection", "eval"):
        assert f"'{primitive_type}'" in model_sql
    assert "'check'" not in model_sql
