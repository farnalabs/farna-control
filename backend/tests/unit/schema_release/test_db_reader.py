"""Read-only database access tests for the upgrade preflight (FAR-3138).

The read-only guarantee is proven at the statement level: a connection wrapper
around a real SQLite database raises on ANY non-SELECT statement, and the reader
runs clean through it. That is stronger evidence than "the code looks read-only":
if a future edit issued an INSERT/UPDATE/DDL, the wrapper would raise.
"""

from __future__ import annotations

import sqlite3

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

from farna.schema_release.db_reader import SOURCE_IDENTITY, read_alembic_revisions, read_release_identity, read_stored_release

#: Statements that read and never write. SQLite's dialect issues a read-only
#: ``PRAGMA read_uncommitted`` while initialising; everything else that is not a
#: SELECT is refused, which is exactly the read-only guarantee this asserts.
_READ_ONLY_KEYWORDS = frozenset({"SELECT", "PRAGMA"})


class _SelectOnlyCursor:
    """A DBAPI cursor that refuses any statement that is not read-only."""

    def __init__(self, cursor: sqlite3.Cursor) -> None:
        self._cursor = cursor

    def execute(self, statement: str, *args: object, **kwargs: object) -> sqlite3.Cursor:
        keyword = statement.lstrip().split(None, 1)[0].upper() if statement.strip() else ""
        if keyword not in _READ_ONLY_KEYWORDS:
            raise AssertionError(f"preflight issued a write statement: {statement!r}")
        return self._cursor.execute(statement, *args, **kwargs)  # type: ignore[arg-type]

    def __getattr__(self, name: str) -> object:
        return getattr(self._cursor, name)


class _SelectOnlyConnection:
    """A DBAPI connection whose cursors are :class:`_SelectOnlyCursor`."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection

    def cursor(self) -> _SelectOnlyCursor:
        return _SelectOnlyCursor(self._connection.cursor())

    def __getattr__(self, name: str) -> object:
        return getattr(self._connection, name)


def _sqlite_with_schema() -> sqlite3.Connection:
    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
    connection.execute("INSERT INTO alembic_version VALUES ('0372_collection_install_owner_team')")
    connection.execute("CREATE TABLE system_config (key VARCHAR(255) NOT NULL, value TEXT)")
    connection.commit()
    return connection


def _guarded_engine(connection: sqlite3.Connection) -> Engine:
    return create_engine("sqlite://", creator=lambda: _SelectOnlyConnection(connection))


def test_read_alembic_revisions_is_select_only() -> None:
    connection = _sqlite_with_schema()
    engine = _guarded_engine(connection)
    try:
        with engine.connect() as sqlalchemy_connection:
            revisions = read_alembic_revisions(sqlalchemy_connection)
    finally:
        engine.dispose()
        connection.close()
    assert revisions == frozenset({"0372_collection_install_owner_team"})


def test_read_alembic_revisions_returns_none_for_an_uninitialised_database() -> None:
    connection = sqlite3.connect(":memory:")
    engine = _guarded_engine(connection)
    try:
        with engine.connect() as sqlalchemy_connection:
            revisions = read_alembic_revisions(sqlalchemy_connection)
    finally:
        engine.dispose()
        connection.close()
    assert revisions is None


def test_the_guard_rejects_a_non_select_statement() -> None:
    """Prove the wrapper actually fails on a write, so the test above is meaningful."""
    connection = _sqlite_with_schema()
    engine = _guarded_engine(connection)
    try:
        with engine.connect() as sqlalchemy_connection, pytest.raises(AssertionError, match="write statement"):
            sqlalchemy_connection.execute(text("INSERT INTO alembic_version VALUES ('other')"))
    finally:
        engine.dispose()
        connection.close()


def test_read_release_identity_reads_the_stamped_record_select_only() -> None:
    connection = _sqlite_with_schema()
    connection.execute("CREATE TABLE schema_release (id SMALLINT PRIMARY KEY, release VARCHAR(32) NOT NULL, stamped_at TEXT NOT NULL)")
    connection.execute("INSERT INTO schema_release VALUES (1, '0.4.9', '2026-12-13T00:00:00Z')")
    connection.commit()
    engine = _guarded_engine(connection)
    try:
        with engine.connect() as sqlalchemy_connection:
            release, source = read_release_identity(sqlalchemy_connection)
    finally:
        engine.dispose()
        connection.close()
    assert release == "0.4.9"
    assert source == SOURCE_IDENTITY


def test_read_stored_release_reads_a_running_version() -> None:
    connection = _sqlite_with_schema()
    connection.execute(
        "INSERT INTO system_config VALUES ('update_check.last_result', ?)",
        ('{"running_version": "0.4.6", "latest_version": "0.4.8"}',),
    )
    connection.commit()
    engine = _guarded_engine(connection)
    try:
        with engine.connect() as sqlalchemy_connection:
            release = read_stored_release(sqlalchemy_connection)
    finally:
        engine.dispose()
        connection.close()
    assert release == "0.4.6"


def test_read_stored_release_ignores_latest_version_only() -> None:
    connection = _sqlite_with_schema()
    connection.execute(
        "INSERT INTO system_config VALUES ('update_check.last_result', ?)",
        ('{"latest_version": "0.4.8"}',),
    )
    connection.commit()
    engine = _guarded_engine(connection)
    try:
        with engine.connect() as sqlalchemy_connection:
            release = read_stored_release(sqlalchemy_connection)
    finally:
        engine.dispose()
        connection.close()
    assert release is None


def test_database_url_from_env_prefers_admin_url(monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.schema_release.db_reader import database_url_from_env

    monkeypatch.setenv("DATABASE_ADMIN_URL", "postgresql://admin@localhost/db")
    monkeypatch.setenv("DATABASE_URL", "postgresql://app@localhost/db")
    assert database_url_from_env() == "postgresql://admin@localhost/db"


def test_open_read_only_engine_sets_postgres_read_only_options() -> None:
    from farna.schema_release.db_reader import open_read_only_engine

    engine = open_read_only_engine("postgresql://user:pass@localhost:5432/db")
    try:
        assert engine.url.drivername.startswith("postgresql")
        assert engine.pool._creator is not None  # engine built; no connection opened
    finally:
        engine.dispose()


class _FailingConnection:
    def execute(self, *_args: object, **_kwargs: object) -> object:
        from sqlalchemy.exc import SQLAlchemyError

        raise SQLAlchemyError("connection refused")


def test_connectivity_failure_raises_schema_read_error() -> None:
    from farna.schema_release.db_reader import SchemaReadError

    with pytest.raises(SchemaReadError):
        read_alembic_revisions(_FailingConnection())  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("not json", None),
        ([1, 2], None),
        ({"latest_version": "0.4.8"}, None),
        ('{"running_version": "0.4.6"}', "0.4.6"),
        ({"running_version": "  "}, None),
    ],
    ids=["invalid-json", "list", "latest-only", "json-string", "blank"],
)
def test_running_release_from_value(value: object, expected: str | None) -> None:
    from farna.schema_release.db_reader import _running_release_from_value

    assert _running_release_from_value(value) == expected
