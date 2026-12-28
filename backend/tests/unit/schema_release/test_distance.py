"""The ONE release-distance definition shared by guard, readiness and preflight.

ADR 072 Decision 2 makes distance a reported fact computed from the database's
stamped release identity and the image release using the generated
released-version record. These tests pin the definition itself AND that the boot
guard, readiness, the upgrade preflight and the launcher preflight all use the
same function object rather than reimplementing it.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import create_engine, text

from farna.core import health as health_module
from farna.db import alignment as alignment_module
from farna.launcher import upgrade as launcher_upgrade
from farna.schema_release import distance, preflight, query
from farna.schema_release.db_reader import (
    SOURCE_IDENTITY,
    SOURCE_REVISION,
    SOURCE_UNRECORDED,
    resolve_release_identity,
)


def test_aligned_distance_is_zero() -> None:
    skew = distance.release_distance("0.4.10", "0.4.10")
    assert skew.direction == distance.DIRECTION_ALIGNED
    assert skew.releases_apart == 0
    assert skew.supported is True


def test_ahead_and_behind_distances_are_release_counts() -> None:
    ahead = distance.release_distance("0.4.10", "0.4.9")
    assert ahead.direction == distance.DIRECTION_AHEAD
    assert ahead.releases_apart == 1
    assert ahead.supported is True

    behind = distance.release_distance("0.4.0", "0.4.10")
    assert behind.direction == distance.DIRECTION_BEHIND
    assert behind.releases_apart == 9
    assert behind.supported is False


def test_missing_identity_is_unknown_distance_not_a_guess() -> None:
    skew = distance.release_distance(None, "0.4.10")
    assert skew.direction == distance.DIRECTION_UNKNOWN
    assert skew.releases_apart is None
    assert "no readable release identity" in skew.detail


def test_a_release_newer_than_the_record_keeps_the_direction_and_refuses_to_fabricate_distance() -> None:
    """An N-1 image may not know release N in its record; direction is reported
    from version ordering and distance stays unknown rather than invented."""
    skew = distance.release_distance("0.9.0", "0.4.10")
    assert skew.direction == distance.DIRECTION_AHEAD
    assert skew.releases_apart is None
    assert skew.supported is False
    assert "release distance unknown" in skew.detail


def test_guard_readiness_preflight_and_launcher_share_the_one_function() -> None:
    """The guard, readiness, the upgrade preflight and the launcher preflight
    all use the SAME shared definition object (ADR 072)."""
    assert alignment_module.release_distance is distance.release_distance
    assert health_module.release_distance is distance.release_distance
    assert preflight.release_distance is distance.release_distance
    assert launcher_upgrade.release_distance is distance.release_distance


def test_docstring_points_readiness_at_core_health() -> None:
    """The module docstring names the readiness module that owns the shared
    distance call, not the thin HTTP wrapper that re-exports it."""
    module_doc = distance.__doc__ or ""
    assert "farna.core.health" in module_doc
    assert "farna.api.routes.health" not in module_doc
    assert "readiness" in (health_module.__doc__ or "").lower()
    assert health_module.release_distance is distance.release_distance


def test_preflight_skew_status_wrapper_uses_the_shared_function() -> None:
    assert preflight.skew_status("0.4.10", "0.4.10") == distance.release_distance("0.4.10", "0.4.10")


def test_manifest_release_floor_cites_adr_072_and_shares_the_release_record() -> None:
    """The signed manifest's ``minimum_upgrade_from`` comes from release_floor,
    which cites ADR 072 and reads the same RELEASE_VERSIONS ordering."""
    assert "ADR 072" in (query.release_floor.__doc__ or "")
    assert distance.RELEASE_VERSIONS is query.RELEASE_VERSIONS


def _sqlite_db(path: Path, *, revision: str, release: str | None) -> None:
    engine = create_engine(f"sqlite:///{path}")
    try:
        with engine.begin() as connection:
            connection.execute(text("CREATE TABLE alembic_version (version_num VARCHAR(255) NOT NULL PRIMARY KEY)"))
            connection.execute(text("INSERT INTO alembic_version (version_num) VALUES (:v)"), {"v": revision})
            if release is not None:
                connection.execute(text("CREATE TABLE schema_release (id SMALLINT PRIMARY KEY, release VARCHAR(32) NOT NULL, stamped_at TEXT NOT NULL)"))
                connection.execute(text("INSERT INTO schema_release VALUES (1, :r, '2026-12-15T00:00:00Z')"), {"r": release})
    finally:
        engine.dispose()


def test_stamped_identity_takes_precedence_over_the_revision_map(tmp_path: Path) -> None:
    """FAR-3204/ADR 072 Open 2: the stamped identity is authoritative even when
    the revision maps to an older release."""
    path = tmp_path / "identity.db"
    _sqlite_db(path, revision="0372_collection_install_owner_team", release="0.4.10")
    engine = create_engine(f"sqlite:///{path}")
    try:
        with engine.connect() as connection:
            release, source = resolve_release_identity(connection)
    finally:
        engine.dispose()
    assert release == "0.4.10"
    assert source == SOURCE_IDENTITY


def test_revision_map_is_the_fallback_when_no_identity_is_stamped(tmp_path: Path) -> None:
    path = tmp_path / "fallback.db"
    _sqlite_db(path, revision="0376_run_events", release=None)
    engine = create_engine(f"sqlite:///{path}")
    try:
        with engine.connect() as connection:
            release, source = resolve_release_identity(connection)
    finally:
        engine.dispose()
    assert release == "0.4.10"
    assert source == SOURCE_REVISION


def test_unmapped_revision_without_identity_is_unrecorded(tmp_path: Path) -> None:
    path = tmp_path / "unknown.db"
    _sqlite_db(path, revision="9999_far_future_release", release=None)
    engine = create_engine(f"sqlite:///{path}")
    try:
        with engine.connect() as connection:
            release, source = resolve_release_identity(connection)
    finally:
        engine.dispose()
    assert release is None
    assert source == SOURCE_UNRECORDED


@pytest.mark.parametrize(
    ("database_release", "image_release", "expected_direction", "expected_distance"),
    [
        ("v0.4.10", "0.4.9", "ahead", 1),
        ("0.4.8", "0.4.10", "behind", 2),
        ("0.4.10", "0.4.10", "aligned", 0),
    ],
    ids=["prefixed-ahead", "behind-two", "aligned"],
)
def test_distance_normalises_version_prefixes(
    database_release: str,
    image_release: str,
    expected_direction: str,
    expected_distance: int,
) -> None:
    skew = distance.release_distance(database_release, image_release)
    assert skew.direction == expected_direction
    assert skew.releases_apart == expected_distance


def test_missing_image_release_is_unknown_distance() -> None:
    skew = distance.release_distance("0.4.10", None)
    assert skew.direction == distance.DIRECTION_UNKNOWN
    assert skew.releases_apart is None
    assert "image has no readable release identity" in skew.detail


def test_unparseable_out_of_record_release_is_unknown_distance() -> None:
    skew = distance.release_distance("not-a-release", "0.4.10")
    assert skew.direction == distance.DIRECTION_UNKNOWN
    assert skew.releases_apart is None
    assert "not-a-release is not covered" in skew.detail


def test_out_of_record_image_release_is_unknown_distance() -> None:
    skew = distance.release_distance("0.4.10", "custom-image")
    assert skew.direction == distance.DIRECTION_UNKNOWN
    assert skew.releases_apart is None
    assert "custom-image is not covered" in skew.detail


def test_numeric_but_uncovered_versions_infer_direction_without_inventing_distance() -> None:
    skew = distance.release_distance("0.4.10", "0.9.0")
    assert skew.direction == distance.DIRECTION_BEHIND
    assert skew.releases_apart is None
    assert skew.supported is False


def test_image_head_maps_to_the_image_release(tmp_path: Path) -> None:
    path = tmp_path / "head.db"
    _sqlite_db(path, revision="0999_untagged", release=None)
    engine = create_engine(f"sqlite:///{path}")
    try:
        with engine.connect() as connection:
            release, source = resolve_release_identity(
                connection,
                image_release="0.4.11",
                image_head="0999_untagged",
            )
    finally:
        engine.dispose()
    assert release == "0.4.11"
    assert source == "this release's head"


def test_multiple_revisions_without_identity_are_unrecorded(tmp_path: Path) -> None:
    path = tmp_path / "multi.db"
    engine = create_engine(f"sqlite:///{path}")
    try:
        with engine.begin() as connection:
            connection.execute(text("CREATE TABLE alembic_version (version_num VARCHAR(255) NOT NULL PRIMARY KEY)"))
            connection.execute(text("INSERT INTO alembic_version (version_num) VALUES ('0376_run_events')"))
            connection.execute(text("INSERT INTO alembic_version (version_num) VALUES ('0378_hitl_claims_pending_expiry_redrive')"))
        with engine.connect() as connection:
            release, source = resolve_release_identity(connection)
    finally:
        engine.dispose()
    assert release is None
    assert source == SOURCE_UNRECORDED


def test_read_release_identity_from_url_reads_a_sqlite_database(tmp_path: Path) -> None:
    from farna.schema_release.db_reader import read_release_identity_from_url

    path = tmp_path / "url.db"
    _sqlite_db(path, revision="0376_run_events", release="0.4.10")
    release, source = read_release_identity_from_url(f"sqlite:///{path}", image_release="0.4.10")
    assert release == "0.4.10"
    assert source == SOURCE_IDENTITY


def test_read_release_identity_from_url_without_a_url_is_unrecorded(monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.schema_release.db_reader import read_release_identity_from_url

    monkeypatch.delenv("DATABASE_ADMIN_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert read_release_identity_from_url() == (None, SOURCE_UNRECORDED)


def test_has_table_returns_false_when_inspection_faults(monkeypatch: pytest.MonkeyPatch) -> None:
    from sqlalchemy.exc import SQLAlchemyError

    from farna.schema_release.db_reader import _has_table

    def _boom(_connection: object) -> object:
        raise SQLAlchemyError("inspection failed")

    monkeypatch.setattr("sqlalchemy.inspect", _boom)
    assert _has_table(object(), "schema_release") is False


def _sqlite_db_with_echo(path: Path, *, revision: str, echo: str) -> None:
    engine = create_engine(f"sqlite:///{path}")
    try:
        with engine.begin() as connection:
            connection.execute(text("CREATE TABLE alembic_version (version_num VARCHAR(255) NOT NULL PRIMARY KEY)"))
            connection.execute(text("INSERT INTO alembic_version (version_num) VALUES (:v)"), {"v": revision})
            connection.execute(text("CREATE TABLE system_config (key VARCHAR(255) NOT NULL, value TEXT)"))
            connection.execute(text("INSERT INTO system_config VALUES ('update_check.last_result', :v)"), {"v": echo})
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_async_resolver_reads_stamped_identity_echo_and_head(tmp_path: Path) -> None:
    from sqlalchemy.ext.asyncio import create_async_engine

    from farna.schema_release.db_reader import SOURCE_ECHO, SOURCE_HEAD, SOURCE_IDENTITY, resolve_release_identity_async

    stamped = tmp_path / "async-stamped.db"
    _sqlite_db(stamped, revision="0372_collection_install_owner_team", release="0.4.10")
    echo = tmp_path / "async-echo.db"
    _sqlite_db_with_echo(echo, revision="0000_unknown", echo='{"running_version": "0.4.0"}')
    head = tmp_path / "async-head.db"
    _sqlite_db(head, revision="0999_untagged_revision", release=None)

    for db_path, expected in [
        (stamped, ("0.4.10", SOURCE_IDENTITY)),
        (echo, ("0.4.0", SOURCE_ECHO)),
    ]:
        engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
        try:
            async with engine.connect() as connection:
                assert await resolve_release_identity_async(connection, image_release="0.4.10") == expected
        finally:
            await engine.dispose()

    head_engine = create_async_engine(f"sqlite+aiosqlite:///{head}")
    try:
        async with head_engine.connect() as connection:
            assert await resolve_release_identity_async(
                connection,
                image_release="0.4.10",
                image_head="0999_untagged_revision",
            ) == ("0.4.10", SOURCE_HEAD)
    finally:
        await head_engine.dispose()


@pytest.mark.asyncio
async def test_async_revision_and_empty_system_config_fallbacks(tmp_path: Path) -> None:
    from sqlalchemy.ext.asyncio import create_async_engine

    from farna.schema_release.db_reader import SOURCE_UNRECORDED, resolve_release_identity_async

    mapped = tmp_path / "async-mapped.db"
    _sqlite_db(mapped, revision="0376_run_events", release=None)
    engine = create_async_engine(f"sqlite+aiosqlite:///{mapped}")
    try:
        async with engine.connect() as connection:
            assert await resolve_release_identity_async(connection) == ("0.4.10", SOURCE_REVISION)
    finally:
        await engine.dispose()

    empty_echo = tmp_path / "async-empty-echo.db"
    raw = create_engine(f"sqlite:///{empty_echo}")
    try:
        with raw.begin() as connection:
            connection.execute(text("CREATE TABLE system_config (key VARCHAR(255) NOT NULL, value TEXT)"))
    finally:
        raw.dispose()
    echo_engine = create_async_engine(f"sqlite+aiosqlite:///{empty_echo}")
    try:
        async with echo_engine.connect() as connection:
            assert await resolve_release_identity_async(connection) == (None, SOURCE_UNRECORDED)
    finally:
        await echo_engine.dispose()


@pytest.mark.asyncio
async def test_async_reader_fault_branches_fail_safe() -> None:
    from sqlalchemy.exc import SQLAlchemyError

    from farna.schema_release.db_reader import (
        SchemaReadError,
        _has_table_async,
        _read_identity_release_async,
        _read_update_check_echo_async,
        read_alembic_revisions_async,
        read_release_identity_async,
    )

    class _InspectFailingConnection:
        async def execute(self, *_args: object, **_kwargs: object) -> object:
            raise SQLAlchemyError("boom")

        async def run_sync(self, *_args: object, **_kwargs: object) -> object:
            raise SQLAlchemyError("boom")

    class _ExecuteFailingConnection:
        async def execute(self, *_args: object, **_kwargs: object) -> object:
            raise SQLAlchemyError("boom")

        async def run_sync(self, *_args: object, **_kwargs: object) -> object:
            return True

    inspect_failing = _InspectFailingConnection()  # type: ignore[arg-type]
    assert await _has_table_async(inspect_failing, "schema_release") is False
    assert await _read_identity_release_async(inspect_failing) is None
    assert await _read_update_check_echo_async(inspect_failing) is None

    execute_failing = _ExecuteFailingConnection()  # type: ignore[arg-type]
    assert await _has_table_async(execute_failing, "schema_release") is True
    assert await _read_identity_release_async(execute_failing) is None
    assert await _read_update_check_echo_async(execute_failing) is None
    assert await read_release_identity_async(execute_failing) == (None, "unrecorded")
    with pytest.raises(SchemaReadError, match="could not connect"):
        await read_alembic_revisions_async(execute_failing)


def test_release_head_or_none_returns_none_on_unreadable_tree(monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.schema_release import schema_tree

    monkeypatch.setattr(schema_tree, "release_head", lambda: "0379_schema_release_identity")
    assert schema_tree.release_head_or_none() == "0379_schema_release_identity"

    def _boom() -> str:
        raise schema_tree.SchemaTreeError("unreadable")

    monkeypatch.setattr(schema_tree, "release_head", _boom)
    assert schema_tree.release_head_or_none() is None


def test_identity_value_is_none_when_the_carrier_has_no_row(tmp_path: Path) -> None:
    path = tmp_path / "empty-carrier.db"
    engine = create_engine(f"sqlite:///{path}")
    try:
        with engine.begin() as connection:
            connection.execute(text("CREATE TABLE schema_release (id SMALLINT PRIMARY KEY, release VARCHAR(32) NOT NULL, stamped_at TEXT NOT NULL)"))
            connection.execute(text("CREATE TABLE alembic_version (version_num VARCHAR(255) NOT NULL PRIMARY KEY)"))
            connection.execute(text("INSERT INTO alembic_version VALUES ('0376_run_events')"))
        with engine.connect() as connection:
            release, source = resolve_release_identity(connection)
    finally:
        engine.dispose()
    assert release == "0.4.10"
    assert source == SOURCE_REVISION


def test_sync_echo_swallows_execute_fault(monkeypatch: pytest.MonkeyPatch) -> None:
    from sqlalchemy.exc import SQLAlchemyError

    from farna.schema_release.db_reader import _read_update_check_echo

    class _FailingConnection:
        def execute(self, *_args: object, **_kwargs: object) -> object:
            raise SQLAlchemyError("boom")

    monkeypatch.setattr("farna.schema_release.db_reader._has_table", lambda _connection, _name: True)
    assert _read_update_check_echo(_FailingConnection()) is None  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_async_echo_without_a_running_version_is_unrecorded(tmp_path: Path) -> None:
    from sqlalchemy.ext.asyncio import create_async_engine

    from farna.schema_release.db_reader import resolve_release_identity_async

    path = tmp_path / "async-latest-only.db"
    _sqlite_db_with_echo(path, revision="0000_unknown", echo='{"latest_version": "0.9.9"}')
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    try:
        async with engine.connect() as connection:
            assert await resolve_release_identity_async(connection) == (None, SOURCE_UNRECORDED)
    finally:
        await engine.dispose()
