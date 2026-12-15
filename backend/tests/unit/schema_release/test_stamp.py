"""The database release identity: writer and reader (FAR-3204).

The single migration owner writes the identity with :func:`stamp_release_identity`
(the same helper the Alembic env calls after a successful upgrade). These tests
prove the write is idempotent, reads back, and survives a fresh connection, using
a real SQLite database so the upsert SQL actually executes.

The real PostgreSQL migration that creates the carrier is exercised end to end
by the migration integration suite (``tests/integration``), which needs Docker;
these unit tests pin the writer/reader contract without it.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

from farna.schema_release.db_reader import (
    SOURCE_ECHO,
    SOURCE_IDENTITY,
    SOURCE_UNRECORDED,
    read_release_identity,
    read_stored_release,
)
from farna.schema_release.stamp import stamp_release_identity

_CREATE_CARRIER = "CREATE TABLE schema_release (id SMALLINT PRIMARY KEY, release VARCHAR(32) NOT NULL, stamped_at TEXT NOT NULL)"


def _carrier_engine(path: Path) -> Engine:
    engine = create_engine(f"sqlite:///{path}")
    with engine.begin() as connection:
        connection.execute(text(_CREATE_CARRIER))
    return engine


def test_identity_reads_back_after_the_write(tmp_path: Path) -> None:
    engine = _carrier_engine(tmp_path / "identity.db")
    try:
        with engine.begin() as connection:
            assert stamp_release_identity(connection, "0.4.8") is True
        with engine.connect() as connection:
            release, source = read_release_identity(connection)
    finally:
        engine.dispose()
    assert release == "0.4.8"
    assert source == SOURCE_IDENTITY


def test_identity_survives_a_fresh_connection(tmp_path: Path) -> None:
    path = tmp_path / "persisted.db"
    first = _carrier_engine(path)
    try:
        with first.begin() as connection:
            stamp_release_identity(connection, "0.4.9")
    finally:
        first.dispose()

    second = create_engine(f"sqlite:///{path}")
    try:
        with second.connect() as connection:
            assert read_stored_release(connection) == "0.4.9"
    finally:
        second.dispose()


def test_stamping_again_updates_the_single_row(tmp_path: Path) -> None:
    engine = _carrier_engine(tmp_path / "idempotent.db")
    try:
        with engine.begin() as connection:
            stamp_release_identity(connection, "0.4.8")
            stamp_release_identity(connection, "0.4.9")
        with engine.connect() as connection:
            rows = connection.execute(text("SELECT id, release FROM schema_release")).fetchall()
            release, source = read_release_identity(connection)
    finally:
        engine.dispose()
    assert [tuple(row) for row in rows] == [(1, "0.4.9")]
    assert release == "0.4.9"
    assert source == SOURCE_IDENTITY


def test_absent_carrier_writes_nothing_and_does_not_raise(tmp_path: Path) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    try:
        with engine.begin() as connection:
            assert stamp_release_identity(connection, "0.4.8") is False
            assert read_release_identity(connection) == (None, SOURCE_UNRECORDED)
    finally:
        engine.dispose()


def test_echo_is_the_fallback_when_the_carrier_is_absent(tmp_path: Path) -> None:
    connection = sqlite3.connect(tmp_path / "echo.db")
    connection.execute("CREATE TABLE system_config (key VARCHAR(255) NOT NULL, value TEXT)")
    connection.execute("INSERT INTO system_config VALUES ('update_check.last_result', ?)", ('{"running_version": "0.4.0"}',))
    connection.commit()
    connection.close()

    engine = create_engine(f"sqlite:///{tmp_path / 'echo.db'}")
    try:
        with engine.connect() as sqlalchemy_connection:
            assert read_release_identity(sqlalchemy_connection) == ("0.4.0", SOURCE_ECHO)
    finally:
        engine.dispose()


def test_identity_takes_precedence_over_the_echo(tmp_path: Path) -> None:
    path = tmp_path / "both.db"
    connection = sqlite3.connect(path)
    connection.execute(_CREATE_CARRIER)
    connection.execute("CREATE TABLE system_config (key VARCHAR(255) NOT NULL, value TEXT)")
    connection.execute("INSERT INTO schema_release VALUES (1, '0.4.9', '2026-12-13T00:00:00Z')")
    connection.execute("INSERT INTO system_config VALUES ('update_check.last_result', ?)", ('{"running_version": "0.4.0"}',))
    connection.commit()
    connection.close()

    engine = create_engine(f"sqlite:///{path}")
    try:
        with engine.connect() as sqlalchemy_connection:
            assert read_release_identity(sqlalchemy_connection) == ("0.4.9", SOURCE_IDENTITY)
    finally:
        engine.dispose()


def test_a_null_identity_value_is_not_treated_as_a_release(tmp_path: Path) -> None:
    path = tmp_path / "blank.db"
    connection = sqlite3.connect(path)
    connection.execute(_CREATE_CARRIER)
    connection.execute("INSERT INTO schema_release VALUES (1, '   ', '2026-12-13T00:00:00Z')")
    connection.commit()
    connection.close()

    engine = create_engine(f"sqlite:///{path}")
    try:
        with engine.connect() as sqlalchemy_connection:
            assert read_release_identity(sqlalchemy_connection) == (None, SOURCE_UNRECORDED)
    finally:
        engine.dispose()


def test_a_real_execute_fault_propagates(tmp_path: Path) -> None:
    """Only a missing carrier is tolerated; a broken table must fail the migration."""
    from sqlalchemy.exc import SQLAlchemyError

    engine = create_engine(f"sqlite:///{tmp_path / 'broken.db'}")
    try:
        with engine.begin() as connection:
            connection.execute(text("CREATE TABLE schema_release (id SMALLINT PRIMARY KEY)"))
        with pytest.raises(SQLAlchemyError), engine.begin() as connection:
            stamp_release_identity(connection, "0.4.8")
    finally:
        engine.dispose()
