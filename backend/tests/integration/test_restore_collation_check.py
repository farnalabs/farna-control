"""The restore's collation-drift check must be valid SQL on a real Postgres.

The unit tests drive ``_check_collation_versions_sync`` through a fake cursor,
which accepts any query text, and the check logs and swallows a failed query.
A query naming a function that does not exist therefore left the check silently
doing nothing. These tests run it against a real server: a clean database must
produce no failure, and a recorded version that differs from the running one
must be reported.

Each test uses a throwaway database because the drift is simulated by rewriting
system-catalog rows.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from urllib.parse import urlsplit, urlunsplit

import psycopg
import pytest

from farna.cli.backup import _check_collation_versions_sync

pytestmark = [pytest.mark.integration]


def _url_for(url: str, database: str) -> str:
    parts = urlsplit(url.replace("postgresql+asyncpg://", "postgresql://", 1))
    return urlunsplit((parts.scheme, parts.netloc, f"/{database}", parts.query, parts.fragment))


@contextmanager
def _throwaway_database(db_url: str, options: str = "") -> Iterator[str]:
    database = f"collation_probe_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(_url_for(db_url, "postgres"), autocommit=True) as maintenance:
        maintenance.execute(f'CREATE DATABASE "{database}" {options}')
        try:
            yield _url_for(db_url, database)
        finally:
            maintenance.execute(f'DROP DATABASE IF EXISTS "{database}" WITH (FORCE)')


@pytest.fixture
def probe_url(db_url: str) -> Iterator[str]:
    with _throwaway_database(db_url) as url:
        yield url


@pytest.fixture
def icu_probe_url(db_url: str) -> Iterator[str]:
    """A database whose default collation is versioned even on a musl server."""
    try:
        with _throwaway_database(db_url, "TEMPLATE template0 LOCALE_PROVIDER icu ICU_LOCALE 'und' LOCALE 'C'") as url:
            yield url
    except psycopg.errors.FeatureNotSupported:
        pytest.skip("this server is built without ICU")


def test_check_runs_cleanly_against_a_real_server(
    probe_url: str,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    with caplog.at_level(logging.ERROR, logger="farna.cli.backup"):
        _check_collation_versions_sync(probe_url)

    assert "collation_version_check_failed" not in caplog.text
    assert "COLLATION VERSION" not in capsys.readouterr().err


def test_check_reports_a_drifted_collation(probe_url: str, capsys: pytest.CaptureFixture[str]) -> None:
    # Keep the major component so the drift is the warn-and-proceed case.
    with psycopg.connect(probe_url, autocommit=True) as conn:
        row = conn.execute("UPDATE pg_collation SET collversion = split_part(pg_collation_actual_version(oid), '.', 1) || '.0.stale' WHERE oid = (SELECT oid FROM pg_collation WHERE pg_collation_actual_version(oid) IS NOT NULL ORDER BY oid LIMIT 1) RETURNING collname").fetchone()
    if row is None:
        pytest.skip("this server's libraries report no collation versions")

    _check_collation_versions_sync(probe_url)

    error = capsys.readouterr().err
    assert "COLLATION VERSION MISMATCH" in error
    assert repr(row[0]) in error


def test_check_reports_a_drifted_database_default_collation(icu_probe_url: str, capsys: pytest.CaptureFixture[str]) -> None:
    with psycopg.connect(icu_probe_url, autocommit=True) as conn:
        row = conn.execute("UPDATE pg_database SET datcollversion = split_part(pg_database_collation_actual_version(oid), '.', 1) || '.0.stale' WHERE datname = current_database() RETURNING datname").fetchone()
    assert row is not None

    _check_collation_versions_sync(icu_probe_url)

    error = capsys.readouterr().err
    assert "COLLATION VERSION MISMATCH" in error
    assert f"default of database {row[0]}" in error
