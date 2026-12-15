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

from farna.api.routes import health as health_module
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
