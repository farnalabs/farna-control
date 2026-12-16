"""The shared database/app release alignment reporter (ADR 072).

The guard reads the revision(s) alembic records in ``alembic_version`` and the
database's stamped release identity, reports the direction and release distance
loudly, and NEVER refuses on skew: a database behind, at, or ahead of this
image proceeds. An unreadable database fails open at boot with a warning.
"""

from __future__ import annotations

import runpy
import sys
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text

from farna.db import alignment

# A synthetic revision no release can know: this is the rollback shape (the
# newer release stamped it into alembic_version, then the old image booted).
# Deliberately NOT a real in-tree revision id, so the ahead case is genuine even
# if ``release_revision_ids`` is not monkeypatched.
_AHEAD_REVISION = "9999_far_future_release"


def _sqlite_url_with_versions(tmp_path: Path, versions: tuple[str, ...], *, table: bool = True) -> str:
    """Create a SQLite DB with an ``alembic_version`` table holding *versions*."""
    url = f"sqlite:///{tmp_path.as_posix()}/alignment.db"
    engine = create_engine(url)
    try:
        with engine.begin() as connection:
            if table:
                connection.execute(text("CREATE TABLE alembic_version (version_num VARCHAR(255) NOT NULL PRIMARY KEY)"))
                for version in versions:
                    connection.execute(text("INSERT INTO alembic_version (version_num) VALUES (:v)"), {"v": version})
    finally:
        engine.dispose()
    return url


def _sqlite_url_with_release(tmp_path: Path, versions: tuple[str, ...], release: str) -> str:
    """Create a SQLite DB with a stamped ``schema_release`` identity row (FAR-3204)."""
    url = _sqlite_url_with_versions(tmp_path, versions)
    engine = create_engine(url)
    try:
        with engine.begin() as connection:
            connection.execute(text("CREATE TABLE schema_release (id SMALLINT PRIMARY KEY, release VARCHAR(32) NOT NULL, stamped_at TEXT NOT NULL)"))
            connection.execute(text("INSERT INTO schema_release VALUES (1, :release, '2026-12-15T00:00:00Z')"), {"release": release})
    finally:
        engine.dispose()
    return url


# ---------------------------------------------------------------------------
# Pure comparison
# ---------------------------------------------------------------------------


def test_ahead_database_is_not_aligned() -> None:
    """A DB revision absent from the release is the "ahead" verdict."""
    result = alignment.check_alignment({_AHEAD_REVISION}, {"0001_baseline"})

    assert result.aligned is False
    assert result.unknown_revisions == {_AHEAD_REVISION}


def test_at_head_database_is_aligned() -> None:
    result = alignment.check_alignment({"0002_head"}, {"0001_baseline", "0002_head"})

    assert result.aligned is True
    assert not result.unknown_revisions


def test_behind_database_is_aligned() -> None:
    """Behind the code is a valid state: it proceeds and migrates forward."""
    result = alignment.check_alignment({"0001_baseline"}, {"0001_baseline", "0002_head"})

    assert result.aligned is True


def test_empty_database_is_aligned() -> None:
    """A fresh database records no revision and must never be refused."""
    assert alignment.check_alignment(set(), {"0001_baseline"}).aligned is True


# ---------------------------------------------------------------------------
# Reading the database
# ---------------------------------------------------------------------------


def test_read_database_revisions_reads_recorded_versions(tmp_path: Path) -> None:
    url = _sqlite_url_with_versions(tmp_path, ("0001_baseline", "0002_head"))

    assert alignment.read_database_revisions(url) == frozenset({"0001_baseline", "0002_head"})


def test_read_database_revisions_missing_table_is_empty(tmp_path: Path) -> None:
    """No table yet = an uninitialised database, not a failure."""
    url = _sqlite_url_with_versions(tmp_path, (), table=False)

    assert not alignment.read_database_revisions(url)


def test_read_database_revisions_unreadable_raises_check_error(tmp_path: Path) -> None:
    """A real read failure is surfaced so the caller can fail open."""
    with pytest.raises(alignment.AlignmentCheckError, match="could not read alembic_version"):
        alignment.read_database_revisions(f"sqlite:///{tmp_path.as_posix()}/missing-dir/nope.db")


def test_read_database_revisions_malformed_url_raises_check_error() -> None:
    """A malformed URL is "cannot check", not an escaping ``ValueError``.

    ``make_url`` rejects a non-numeric port with a bare ``ValueError``; it must
    not escape the documented fail-open contract.
    """
    with pytest.raises(alignment.AlignmentCheckError, match="could not read alembic_version"):
        alignment.read_database_revisions("postgresql+psycopg://u:p@db:not-a-port/farna_control")


# ---------------------------------------------------------------------------
# URL translation (Postgres is the only runtime database)
# ---------------------------------------------------------------------------


def test_sync_url_translates_the_async_driver() -> None:
    assert alignment._sync_url("postgresql+asyncpg://u:p@db:5432/farna_control") == "postgresql+psycopg://u:p@db:5432/farna_control"


def test_sync_url_translates_the_legacy_postgres_alias() -> None:
    assert alignment._sync_url("postgres://u:p@db:5432/farna_control") == "postgresql+psycopg://u:p@db:5432/farna_control"


def test_sync_url_leaves_an_already_sync_url_untouched() -> None:
    url = "postgresql+psycopg://u:p@db:5432/farna_control"

    assert alignment._sync_url(url) == url


# ---------------------------------------------------------------------------
# The release's own revisions
# ---------------------------------------------------------------------------


def test_release_head_matches_the_alembic_current_head() -> None:
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    from farna.db.health_checks import resolve_alembic_ini, resolve_migration_script_location

    ini = resolve_alembic_ini()
    config = Config(str(ini))
    config.set_main_option("script_location", str(resolve_migration_script_location(ini)))
    head = ScriptDirectory.from_config(config).get_current_head()

    assert head
    assert alignment.release_head() == head


def test_release_head_is_none_when_the_tree_cannot_be_read(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("farna.schema_release.schema_tree.release_head", lambda: (_ for _ in ()).throw(RuntimeError("bad tree")))
    assert alignment.release_head() is None


def test_release_revisions_contains_the_current_head() -> None:
    """The release revision set must include alembic's current head."""
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    from farna.db.health_checks import resolve_alembic_ini, resolve_migration_script_location

    ini = resolve_alembic_ini()
    config = Config(str(ini))
    config.set_main_option("script_location", str(resolve_migration_script_location(ini)))
    head = ScriptDirectory.from_config(config).get_current_head()

    assert head
    assert head in alignment.release_revision_ids()


# ---------------------------------------------------------------------------
# ensure_release_aligned
# ---------------------------------------------------------------------------


def test_ensure_release_aligned_reports_ahead_without_refusing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """ADR 072 Decision 1: an ahead database is reported loudly, never refused."""
    url = _sqlite_url_with_release(tmp_path, ("0378_hitl_claims_pending_expiry_redrive",), "0.4.10")
    monkeypatch.setattr(alignment, "release_revision_ids", lambda: frozenset({"0001_baseline"}))
    monkeypatch.setattr(alignment, "app_version", lambda: "0.4.9")

    with caplog.at_level("WARNING", logger="farna.db.alignment"):
        result = alignment.ensure_release_aligned(url)

    assert result.aligned is False
    messages = "\n".join(record.getMessage() for record in caplog.records)
    assert "DATABASE AHEAD" in messages
    assert "0.4.10" in messages
    assert "0.4.9" in messages
    assert "by 1 release(s)" in messages
    assert alignment.RECOVERY_COMMAND in messages


def test_ensure_release_aligned_allows_behind(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    url = _sqlite_url_with_versions(tmp_path, ("0001_baseline",))
    monkeypatch.setattr(alignment, "release_revision_ids", lambda: frozenset({"0001_baseline", "0002_head"}))

    result = alignment.ensure_release_aligned(url)

    assert result.aligned is True


# ---------------------------------------------------------------------------
# The refusal message
# ---------------------------------------------------------------------------


def test_refusal_message_names_database_revision_app_version_and_recovery(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(alignment, "app_version", lambda: "9.9.9")
    result = alignment.check_alignment({_AHEAD_REVISION}, {"0001_baseline"})

    message = alignment.format_refusal(result)

    assert _AHEAD_REVISION in message
    assert "9.9.9" in message
    assert alignment.RECOVERY_COMMAND in message
    assert "\n" not in message


# ---------------------------------------------------------------------------
# main(): the ``python -m farna.db.alignment`` contract
# ---------------------------------------------------------------------------


def test_main_ahead_reports_distance_and_proceeds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """ADR 072 Decisions 1/2: ahead is reported (direction, distance, recovery) and exits 0."""
    url = _sqlite_url_with_release(tmp_path, (_AHEAD_REVISION,), "0.4.10")
    monkeypatch.setenv("DATABASE_ADMIN_URL", url)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(alignment, "release_revision_ids", lambda: frozenset({"0001_baseline"}))
    monkeypatch.setattr(alignment, "app_version", lambda: "0.4.9")

    status = alignment.main([])

    assert status is None
    captured = capsys.readouterr()
    assert "DATABASE AHEAD" in captured.out
    assert "by 1 release(s)" in captured.out
    assert "0.4.10" in captured.out
    assert "0.4.9" in captured.out
    assert alignment.RECOVERY_COMMAND in captured.out
    assert _AHEAD_REVISION in captured.out
    assert "never downgrade" in captured.out


def test_main_behind_reports_distance_and_proceeds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """A database behind the image is reported too, and migrates forward."""
    url = _sqlite_url_with_release(tmp_path, ("0376_run_events",), "0.4.8")
    monkeypatch.setenv("DATABASE_ADMIN_URL", url)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(alignment, "release_revision_ids", lambda: frozenset({"0376_run_events"}))
    monkeypatch.setattr(alignment, "app_version", lambda: "0.4.10")

    status = alignment.main([])

    assert status is None
    captured = capsys.readouterr()
    assert "DATABASE BEHIND" in captured.out
    assert "by 2 release(s)" in captured.out
    assert "migrates the schema forward" in captured.out


def test_main_at_head_proceeds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    url = _sqlite_url_with_versions(tmp_path, ("0002_head",))
    monkeypatch.setenv("DATABASE_ADMIN_URL", url)
    monkeypatch.setattr(alignment, "release_revision_ids", lambda: frozenset({"0001_baseline", "0002_head"}))

    assert alignment.main([]) is None


def test_main_behind_proceeds_to_the_migrate_step(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Behind is allowed: status 0 means ``set -e`` continues to ``alembic upgrade``.

    The entrypoint ordering (guard immediately before the migrate command) is
    pinned in ``test_alignment_entrypoints.py``.
    """
    url = _sqlite_url_with_versions(tmp_path, ("0001_baseline",))
    monkeypatch.setenv("DATABASE_ADMIN_URL", url)
    monkeypatch.setattr(alignment, "release_revision_ids", lambda: frozenset({"0001_baseline", "0002_head"}))

    assert alignment.main([]) is None


def test_main_prefers_admin_url_to_runtime_url(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """Migrations run as the owner role; DATABASE_ADMIN_URL wins."""
    admin_url = _sqlite_url_with_release(tmp_path, (_AHEAD_REVISION,), "0.4.10")
    monkeypatch.setenv("DATABASE_ADMIN_URL", admin_url)
    monkeypatch.setenv("DATABASE_URL", "sqlite:///" + tmp_path.as_posix() + "/unused.db")
    monkeypatch.setattr(alignment, "release_revision_ids", lambda: frozenset({"0001_baseline"}))
    monkeypatch.setattr(alignment, "app_version", lambda: "0.4.9")

    assert alignment.main([]) is None
    assert "DATABASE AHEAD" in capsys.readouterr().out


def test_main_without_database_url_proceeds_with_warning(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.delenv("DATABASE_ADMIN_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)

    assert alignment.main([]) is None
    assert "skipping" in capsys.readouterr().err


def test_main_unreadable_database_proceeds_with_warning(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """Fail open: a check that cannot run never blocks a forward upgrade, and
    the warning carries the real fault so the migration runner can report it."""
    monkeypatch.setenv("DATABASE_ADMIN_URL", f"sqlite:///{tmp_path.as_posix()}/missing-dir/nope.db")
    monkeypatch.delenv("DATABASE_URL", raising=False)

    assert alignment.main([]) is None
    stderr = capsys.readouterr().err
    assert "skipped" in stderr
    assert "could not read" in stderr


def test_unknown_distance_report_names_a_readable_database_release(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A readable release whose distance is unknown is named, not collapsed to 'unrecorded'."""
    url = _sqlite_url_with_release(tmp_path, ("0001_baseline",), "not-a-release")
    monkeypatch.setattr(alignment, "release_revision_ids", lambda: frozenset({"0001_baseline"}))
    monkeypatch.setattr(alignment, "app_version", lambda: "not-an-image")

    report = alignment.evaluate_alignment(url)

    assert report.readable is True
    assert report.database_release == "not-a-release"
    assert report.database_release_source == "schema_release"
    assert report.message is not None
    assert "DATABASE RELEASE DISTANCE UNKNOWN: database release not-a-release, image release not-an-image" in report.message
    assert "unrecorded (schema_release)" not in report.message


def test_describe_alignment_names_the_missing_release_source() -> None:
    """A missing release with a named source keeps the source in the label."""
    result = alignment.AlignmentResult(frozenset(), frozenset())
    skew = alignment.SkewStatus("unknown", None, False, "distance unknown")
    message = alignment._describe_alignment(result, skew, None, "schema_release", "0.4.10")
    assert message is not None
    assert "database release unrecorded (schema_release), image release 0.4.10" in message


def test_main_unreadable_release_identity_does_not_refuse_skew(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """A database with an unknown revision and no stamped release identity is
    reported as ahead-with-unknown-distance and still exits 0 (never 78)."""
    url = _sqlite_url_with_versions(tmp_path, (_AHEAD_REVISION,))
    monkeypatch.setenv("DATABASE_ADMIN_URL", url)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(alignment, "release_revision_ids", lambda: frozenset({"0001_baseline"}))

    assert alignment.main([]) is None
    out = capsys.readouterr().out
    assert "DATABASE AHEAD" in out
    assert "release distance unknown" in out
    assert alignment.RECOVERY_COMMAND in out


def test_main_malformed_database_url_proceeds_with_warning(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """A malformed URL is also a fail-open skip, not an uncaught ``ValueError``."""
    monkeypatch.setenv("DATABASE_ADMIN_URL", "postgresql+psycopg://u:p@db:not-a-port/farna_control")
    monkeypatch.delenv("DATABASE_URL", raising=False)

    assert alignment.main([]) is None
    assert "skipped" in capsys.readouterr().err


def test_module_entrypoint_runs_as_main(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """``if __name__ == "__main__"`` must actually dispatch to ``main()``.

    Running the module file as a script (``run_name="__main__"``) is the only
    way the ``python -m farna.db.alignment`` entrypoints hit that guard; the
    import-time false arc is covered everywhere else. A malformed URL keeps it
    fast and fail-open (no real database is contacted).
    """
    monkeypatch.setenv("DATABASE_ADMIN_URL", "postgresql+psycopg://u:p@db:not-a-port/farna_control")
    monkeypatch.delenv("DATABASE_URL", raising=False)

    with pytest.raises(SystemExit) as excinfo:
        runpy.run_path(alignment.__file__, run_name="__main__")

    assert excinfo.value.code == 0
    assert "skipped" in capsys.readouterr().err


def test_module_entrypoint_report_mode_reads_sys_argv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """``python -m farna.db.alignment --report`` must actually enter report mode.

    ``__main__`` calls ``main()`` with no argument, so ``main`` has to read the
    real command line from ``sys.argv``.  A regression here made an ahead
    database exit 78 instead of printing ``ahead``, and the entrypoint's
    ``|| ALIGNMENT_STATE="ok"`` swallowed it into a migration that crash-looped
    (FAR-3132).  Driving the module through ``run_name="__main__"`` with
    ``--report`` in ``sys.argv`` is the only test that covers that path; the
    entrypoint tests stub ``python`` and the unit tests pass ``argv`` directly.
    """
    url = _sqlite_url_with_versions(tmp_path, (_AHEAD_REVISION,))
    monkeypatch.setenv("DATABASE_ADMIN_URL", url)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    # ``run_path`` re-executes the module, so patch the lazily-imported sources
    # the fresh module reaches for rather than the already-imported ``alignment``.
    monkeypatch.setattr("farna.db.migration_guard.release_revision_ids", lambda: {"0001_baseline"})
    monkeypatch.setattr("farna.version.get_version", lambda: "9.9.9")
    monkeypatch.setattr(sys, "argv", ["farna.db.alignment", "--report"])

    with pytest.raises(SystemExit) as excinfo:
        runpy.run_path(alignment.__file__, run_name="__main__")

    assert excinfo.value.code == 0
    captured = capsys.readouterr()
    assert captured.out == f"{alignment.STATE_AHEAD}\n"
    assert _AHEAD_REVISION in captured.err
    assert "9.9.9" in captured.err


def test_unreadable_release_tree_is_a_check_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    url = _sqlite_url_with_versions(tmp_path, ("0001_baseline",))

    def _boom() -> frozenset[str]:
        raise RuntimeError("tree unavailable")

    monkeypatch.setattr("farna.db.migration_guard.release_revision_ids", _boom)

    with pytest.raises(alignment.AlignmentCheckError, match="could not read the release migration tree"):
        alignment.ensure_release_aligned(url)


# ---------------------------------------------------------------------------
# FAR-3132 / ADR 072 Decision 3: the report mode an entrypoint branches on.
#
# Both modes are reporters: there is no refusal exit status for skew. The default
# mode prints the loud human report and ALWAYS returns 0. ``--report`` is the
# mode a container entrypoint uses: it prints ONE verdict token on stdout, the
# loud human reason on stderr, and ALWAYS returns 0 so the entrypoint - not the
# guard - decides whether to skip the migration.
# ---------------------------------------------------------------------------


def test_evaluate_reports_ahead_for_an_unknown_revision(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    url = _sqlite_url_with_versions(tmp_path, (_AHEAD_REVISION,))
    monkeypatch.setattr(alignment, "release_revision_ids", lambda: frozenset({"0001_baseline"}))

    assert alignment._evaluate(url)[0] == alignment.STATE_AHEAD


def test_evaluate_reports_ok_when_at_or_behind_head(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    url = _sqlite_url_with_versions(tmp_path, ("0001_baseline",))
    monkeypatch.setattr(alignment, "release_revision_ids", lambda: frozenset({"0001_baseline", "0002_head"}))

    assert alignment._evaluate(url)[0] == alignment.STATE_OK


def test_evaluate_fails_open_on_an_unreadable_database(tmp_path: Path) -> None:
    """Fail open (ADR 072 Decision 6): an unreadable DB is "ok", never "ahead"."""
    assert alignment._evaluate(f"sqlite:///{tmp_path.as_posix()}/missing-dir/nope.db")[0] == alignment.STATE_OK


def test_evaluate_without_a_url_is_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DATABASE_ADMIN_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)

    assert alignment._evaluate(None)[0] == alignment.STATE_OK


def test_report_mode_ahead_prints_ahead_and_returns_zero(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """Ahead in report mode: verdict on stdout, reason on stderr, exit 0 (never 78)."""
    url = _sqlite_url_with_versions(tmp_path, (_AHEAD_REVISION,))
    monkeypatch.setenv("DATABASE_ADMIN_URL", url)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(alignment, "release_revision_ids", lambda: frozenset({"0001_baseline"}))
    monkeypatch.setattr(alignment, "app_version", lambda: "9.9.9")

    status = alignment.main(["--report"])

    assert status is None
    captured = capsys.readouterr()
    assert captured.out == f"{alignment.STATE_AHEAD}\n"
    # The loud human reason is preserved on stderr for the entrypoint's log.
    assert _AHEAD_REVISION in captured.err
    assert "9.9.9" in captured.err


def test_report_mode_ahead_reports_the_distance_on_stderr(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """Report mode keeps stdout to the single token and logs the release distance on stderr."""
    url = _sqlite_url_with_release(tmp_path, ("0378_hitl_claims_pending_expiry_redrive",), "0.4.10")
    monkeypatch.setenv("DATABASE_ADMIN_URL", url)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(alignment, "release_revision_ids", lambda: frozenset({"0378_hitl_claims_pending_expiry_redrive"}))
    monkeypatch.setattr(alignment, "app_version", lambda: "0.4.9")

    assert alignment.main(["--report"]) is None
    captured = capsys.readouterr()
    assert captured.out == f"{alignment.STATE_AHEAD}\n"
    assert "DATABASE AHEAD" in captured.err
    assert "by 1 release(s)" in captured.err


def test_report_mode_behind_prints_ok_and_logs_distance(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    url = _sqlite_url_with_release(tmp_path, ("0376_run_events",), "0.4.8")
    monkeypatch.setenv("DATABASE_ADMIN_URL", url)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(alignment, "release_revision_ids", lambda: frozenset({"0376_run_events"}))
    monkeypatch.setattr(alignment, "app_version", lambda: "0.4.10")

    assert alignment.main(["--report"]) is None
    captured = capsys.readouterr()
    assert captured.out == f"{alignment.STATE_OK}\n"
    assert "DATABASE BEHIND" in captured.err
    assert "by 2 release(s)" in captured.err


def test_report_mode_at_head_prints_ok(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    url = _sqlite_url_with_versions(tmp_path, ("0002_head",))
    monkeypatch.setenv("DATABASE_ADMIN_URL", url)
    monkeypatch.setattr(alignment, "release_revision_ids", lambda: frozenset({"0001_baseline", "0002_head"}))

    assert alignment.main(["--report"]) is None
    assert capsys.readouterr().out == f"{alignment.STATE_OK}\n"


def test_report_mode_unreadable_prints_ok_with_warning(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """An unreadable DB is fail-open in report mode too, with a loud warning."""
    monkeypatch.setenv("DATABASE_ADMIN_URL", f"sqlite:///{tmp_path.as_posix()}/missing-dir/nope.db")
    monkeypatch.delenv("DATABASE_URL", raising=False)

    assert alignment.main(["--report"]) is None
    captured = capsys.readouterr()
    assert captured.out == f"{alignment.STATE_OK}\n"
    assert "skipped" in captured.err


def test_report_mode_without_a_url_prints_ok_with_warning(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.delenv("DATABASE_ADMIN_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)

    assert alignment.main(["--report"]) is None
    captured = capsys.readouterr()
    assert captured.out == f"{alignment.STATE_OK}\n"
    assert "could not run" in captured.err


def test_default_mode_never_refuses_ahead(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """ADR 072 Decision 1: the default mode is a reporter, never a refusal."""
    url = _sqlite_url_with_versions(tmp_path, (_AHEAD_REVISION,))
    monkeypatch.setenv("DATABASE_ADMIN_URL", url)
    monkeypatch.setattr(alignment, "release_revision_ids", lambda: frozenset({"0001_baseline"}))

    assert alignment.main([]) is None
    assert "DATABASE AHEAD" in capsys.readouterr().out


def test_main_aligned_clean_is_quiet(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """An aligned database with a matching stamped identity logs nothing and exits 0."""
    url = _sqlite_url_with_release(tmp_path, ("0001_baseline",), "0.4.10")
    monkeypatch.setenv("DATABASE_ADMIN_URL", url)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(alignment, "release_revision_ids", lambda: frozenset({"0001_baseline"}))
    monkeypatch.setattr(alignment, "app_version", lambda: "0.4.10")

    assert alignment.main([]) is None
    captured = capsys.readouterr()
    assert not captured.out
    assert not captured.err


def test_ensure_release_aligned_logs_aligned_at_debug(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    url = _sqlite_url_with_release(tmp_path, ("0001_baseline",), "0.4.10")
    monkeypatch.setattr(alignment, "release_revision_ids", lambda: frozenset({"0001_baseline"}))
    monkeypatch.setattr(alignment, "app_version", lambda: "0.4.10")

    with caplog.at_level("DEBUG", logger="farna.db.alignment"):
        result = alignment.ensure_release_aligned(url)
    assert result.aligned is True
    assert "aligned with image release" in caplog.text


def test_evaluate_without_an_alembic_version_table_is_readable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A database with no alembic_version table reads as no revisions (not an error)."""
    url = _sqlite_url_with_versions(tmp_path, (), table=False)
    monkeypatch.setattr(alignment, "release_revision_ids", lambda: frozenset())
    monkeypatch.setattr(alignment, "app_version", lambda: "0.4.10")

    report = alignment.evaluate_alignment(url)
    assert report.readable is True
    assert report.state == alignment.STATE_OK
    assert not report.alignment.db_revisions
    assert report.message is not None
    assert "database release unrecorded," in report.message
    assert "unrecorded (unrecorded)" not in report.message


def test_evaluate_unmapped_head_revision_resolves_to_this_image_release(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An unmapped head revision with no stamped identity resolves via the shipped head."""
    url = _sqlite_url_with_versions(tmp_path, ("0999_untagged_revision",))
    monkeypatch.setattr(alignment, "release_revision_ids", lambda: frozenset({"0999_untagged_revision"}))
    monkeypatch.setattr(alignment, "app_version", lambda: "0.4.10")
    monkeypatch.setattr(alignment, "release_head", lambda: "0999_untagged_revision")

    report = alignment.evaluate_alignment(url)
    assert report.readable is True
    assert report.state == alignment.STATE_OK
    assert report.database_release == "0.4.10"
    assert report.database_release_source == "this release's head"
    assert report.skew.direction == "aligned"
    assert report.message is None
