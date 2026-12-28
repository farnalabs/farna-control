"""Architecture gate: a migration may not open an unallowlisted side connection.

The online Alembic environment runs the whole upgrade chain in one transaction.
A migration that opens ``bind.engine.connect()`` / ``connection.engine.begin()``
escapes that transaction, so apply atomicity holds only if no migration does it
without a named, reviewed exception.

Every exception is an entry in ``migration_side_connection_allowlist.txt``, and
must state both halves of the risk: why the step cannot be transactional, and
why re-running it is safe when the ``alembic_version`` bump rolls back.

The scanner is proven against synthetic migrations so the gate cannot pass by
silently matching nothing.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
MIGRATIONS_DIR = REPO_ROOT / "backend" / "src" / "farna" / "db" / "migrations"
VERSIONS_DIR = MIGRATIONS_DIR / "versions"
ENV_PATH = MIGRATIONS_DIR / "env.py"
ALLOWLIST_PATH = Path(__file__).resolve().parent / "migration_side_connection_allowlist.txt"


def _load_gate():
    gate_path = REPO_ROOT / "scripts" / "migration_atomicity_gate.py"
    spec = importlib.util.spec_from_file_location("migration_atomicity_gate_under_test", gate_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {gate_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


GATE = _load_gate()


def _write(path: Path, source: str) -> Path:
    path.write_text(source, encoding="utf-8")
    return path


def _allowlist(tmp_path: Path, lines: list[str]) -> Path:
    return _write(tmp_path / "allowlist.txt", "\n".join(lines) + "\n")


def _side_connection_migration(revision: str = "0351_side") -> str:
    template = """\"\"\"Migration that escapes the chain transaction.\"\"\"
from alembic import op


revision = 'REVISION_ID'
down_revision = '0350_base'


def upgrade() -> None:
    bind = op.get_bind()
    with bind.engine.connect() as side_conn:
        side_conn.execute('UPDATE t SET x = 1')
"""
    return template.replace("REVISION_ID", revision)


def test_shipped_migrations_have_no_unallowlisted_side_connection() -> None:
    assert ALLOWLIST_PATH.is_file()
    assert not GATE.scan_migrations(MIGRATIONS_DIR, ALLOWLIST_PATH)


def test_shipped_env_preflight_widening_is_the_detected_allowlisted_exception() -> None:
    assert [violation.key for violation in GATE.classify_env_file(ENV_PATH, {})] == ["env.py:do_run_migrations:connection.engine.begin"]
    allowlist = GATE.parse_allowlist(ALLOWLIST_PATH)
    assert not GATE.classify_env_file(ENV_PATH, allowlist)


def test_new_unallowlisted_side_connection_migration_is_rejected(tmp_path: Path) -> None:
    versions = tmp_path / "versions"
    versions.mkdir()
    migration = _write(versions / "0351_side.py", _side_connection_migration())
    allowlist = _allowlist(tmp_path, ["0350_base | pre-existing exception | safe to repeat"])

    violations = GATE.scan_versions(versions, GATE.parse_allowlist(allowlist))

    assert len(violations) == 1
    assert violations[0].path == migration
    assert violations[0].key == "0351_side"
    assert "engine.connect" in violations[0].expression
    assert "not allowlisted" in violations[0].render()


def test_new_side_connection_migration_is_accepted_when_allowlisted_with_both_reasons(tmp_path: Path) -> None:
    versions = tmp_path / "versions"
    versions.mkdir()
    _write(versions / "0351_side.py", _side_connection_migration())
    allowlist = _allowlist(
        tmp_path,
        ["0351_side | cannot share the chain transaction because X | safe to repeat because Y"],
    )

    assert not GATE.scan_versions(versions, GATE.parse_allowlist(allowlist))


def test_new_side_connection_migration_with_empty_justification_is_rejected(tmp_path: Path) -> None:
    versions = tmp_path / "versions"
    versions.mkdir()
    _write(versions / "0351_side.py", _side_connection_migration())
    allowlist = _allowlist(tmp_path, ["0351_side |  | safe to repeat"])

    with pytest.raises(ValueError, match="expected key"):
        GATE.parse_allowlist(allowlist)


def test_new_connection_engine_begin_migration_is_rejected(tmp_path: Path) -> None:
    migration = _write(
        tmp_path / "0352_side.py",
        """revision = '0352_side'
down_revision = '0351_side'
from alembic import op


def upgrade() -> None:
    connection = op.get_bind()
    with connection.engine.begin() as side:
        side.execute('SELECT 1')
""",
    )
    allowlist = _allowlist(tmp_path, [])

    violations = GATE.classify_file(migration, GATE.parse_allowlist(allowlist))

    assert [violation.expression for violation in violations] == ["connection.engine.begin"]


def test_autocommit_escape_hatch_is_rejected(tmp_path: Path) -> None:
    migration = _write(
        tmp_path / "0353_autocommit.py",
        """revision = '0353_autocommit'
down_revision = '0352_side'
from alembic import op


def upgrade() -> None:
    bind = op.get_bind()
    bind.execution_options(isolation_level='AUTOCOMMIT')
""",
    )
    allowlist = _allowlist(tmp_path, [])

    violations = GATE.classify_file(migration, GATE.parse_allowlist(allowlist))

    assert len(violations) == 1
    assert "execution_options" in violations[0].expression


def test_create_engine_in_a_migration_is_rejected(tmp_path: Path) -> None:
    migration = _write(
        tmp_path / "0354_create_engine.py",
        """revision = '0354_create_engine'
down_revision = '0353_autocommit'
from sqlalchemy import create_engine


def upgrade() -> None:
    engine = create_engine('postgresql+psycopg://example')
    with engine.connect() as side:
        side.execute('SELECT 1')
""",
    )
    allowlist = _allowlist(tmp_path, [])

    violations = GATE.classify_file(migration, GATE.parse_allowlist(allowlist))

    expressions = [violation.expression for violation in violations]
    assert "create_engine" in expressions
    assert "engine.connect" in expressions


def test_prose_about_a_side_connection_is_not_a_side_connection(tmp_path: Path) -> None:
    migration = _write(
        tmp_path / "0355_prose.py",
        """\"\"\"Runs on the migration connection, never bind.engine.connect().\"\"\"
revision = '0355_prose'
down_revision = '0354_create_engine'
from alembic import op


def upgrade() -> None:
    bind = op.get_bind()
    bind.execute('UPDATE t SET x = 1')
""",
    )
    allowlist = _allowlist(tmp_path, [])

    assert not GATE.classify_file(migration, GATE.parse_allowlist(allowlist))


def test_duplicate_allowlist_revision_is_rejected(tmp_path: Path) -> None:
    allowlist = _allowlist(
        tmp_path,
        [
            "0351_side | reason one | reason two",
            "0351_side | other reason | other safety",
        ],
    )

    with pytest.raises(ValueError, match="duplicate key"):
        GATE.parse_allowlist(allowlist)


def test_unlisted_env_side_connection_is_rejected(tmp_path: Path) -> None:
    env_file = _write(
        tmp_path / "env.py",
        """def do_run_migrations(connection):
    with connection.engine.begin() as side:
        side.execute('SELECT 1')
""",
    )

    violations = GATE.classify_env_file(env_file, {})

    assert [violation.key for violation in violations] == ["env.py:do_run_migrations:connection.engine.begin"]
    assert [violation.expression for violation in violations] == ["connection.engine.begin"]
    assert "not allowlisted" in violations[0].render()
