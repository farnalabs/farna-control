"""``farna-control upgrade preflight`` - report an upgrade before committing (FAR-3138).

This module owns only the ``preflight`` subcommand; the ``upgrade`` group itself
lives in :mod:`farna.cli.main` (it also carries the native bundle upgrade). It is
READ-ONLY by design: it reports what an upgrade will do (the database's schema
revision and release, the supported skew window, upgrade stops, the migrations
that would run, and the backup on disk) and never migrates, never writes, and
never needs the application to be running.

Run it from the TARGET release, against the OLD database, before the new release
starts - that is the only ordering in which the target's migration files are on
disk::

    # from the new release, before it serves:
    farna-control upgrade preflight --db-url "$DATABASE_ADMIN_URL"

Exit codes (see ``docs/upgrade-process.md``):
0 supported, 2 usage/environment, 3 outside the window, 4 needs step-through,
5 unknown.

IMPORT HYGIENE: module scope is click + stdlib only; the schema-release modules
are imported lazily inside the command, so loading the command never pulls in
SQLAlchemy or Alembic.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING

import click

if TYPE_CHECKING:
    from farna.schema_release.migration_classifier import MigrationImpact
    from farna.schema_release.preflight import PreflightReport
    from farna.schema_release.schema_tree import MigrationFile

#: Environment variable naming a backup directory when ``--backup-dir`` is absent.
_BACKUP_DIR_ENV = "FARNA_CONTROL_BACKUP_DIR"


@click.command("preflight")
@click.option("--db-url", default=None, help="Database URL to read (default: DATABASE_ADMIN_URL, then DATABASE_URL).")
@click.option("--current-release", "current_release", default=None, help="Release the database is at; overrides deriving it from the schema revision.")
@click.option("--target-release", "target_release", default=None, help="Release being installed (default: this release's version).")
@click.option("--backup-dir", "backup_dir", type=click.Path(file_okay=False, path_type=Path), default=None, help="Directory holding pre-upgrade snapshots (default: $FARNA_CONTROL_BACKUP_DIR, then --data-dir).")
@click.option("--data-dir", "data_dir", type=click.Path(file_okay=False, path_type=Path), default=None, help="Native data dir; its pre-upgrade snapshots live at its root.")
@click.option("--fresh-hours", "fresh_hours", type=float, default=24.0, show_default=True, help="Advisory age threshold for a pre-upgrade backup; it never changes the verdict.")
@click.option("--json", "as_json", is_flag=True, default=False, help="Emit a stable JSON object instead of text.")
@click.pass_context
def preflight(
    ctx: click.Context,
    db_url: str | None,
    current_release: str | None,
    target_release: str | None,
    backup_dir: Path | None,
    data_dir: Path | None,
    fresh_hours: float,
    as_json: bool,
) -> None:
    """Report what an upgrade will do before the operator commits (read-only)."""
    from farna.schema_release.db_reader import (
        SchemaReadError,
        database_url_from_env,
        open_read_only_engine,
        read_alembic_revisions,
        read_stored_release,
    )
    from farna.schema_release.migration_classifier import ClassifierUnavailableError, classify_migrations
    from farna.schema_release.preflight import (
        EXIT_USAGE,
        SOURCE_OVERRIDE,
        SOURCE_UNRECORDED,
        derive_current_release,
        discover_pre_upgrade_backup,
        evaluate_preflight,
    )
    from farna.schema_release.query import normalise_version
    from farna.schema_release.record import RELEASE_VERSIONS
    from farna.schema_release.schema_tree import (
        SchemaTreeError,
        UnknownRevisionError,
        all_migrations,
        migrations_between,
        release_head,
    )
    from farna.version import get_version

    target = normalise_version(target_release) if target_release else normalise_version(get_version())

    url = db_url or database_url_from_env()
    if not url:
        click.echo("upgrade preflight: no database URL; pass --db-url or set DATABASE_ADMIN_URL/DATABASE_URL", err=True)
        ctx.exit(EXIT_USAGE)

    engine = None
    try:
        engine = open_read_only_engine(url)
        with engine.connect() as connection:
            revisions = read_alembic_revisions(connection)
            stored_release = read_stored_release(connection)
    except SchemaReadError as exc:
        click.echo(f"upgrade preflight: {exc}", err=True)
        ctx.exit(EXIT_USAGE)
    except Exception as exc:  # a connection/engine fault is an environment error
        click.echo(f"upgrade preflight: could not read the database: {exc}", err=True)
        ctx.exit(EXIT_USAGE)
    finally:
        if engine is not None:
            engine.dispose()

    revision: str | None = None
    revision_note = ""
    if revisions:
        if len(revisions) == 1:
            revision = next(iter(revisions))
        else:
            revision_note = f"the database records multiple revisions ({', '.join(sorted(revisions))}); no single release can be derived"

    head: str | None = None
    try:
        head = release_head()
    except SchemaTreeError:
        head = None

    resolved_current: str | None
    current_source: str
    if current_release is not None:
        resolved_current = normalise_version(current_release)
        current_source = SOURCE_OVERRIDE
    else:
        resolved_current, current_source = derive_current_release(revision, target, head)
        if resolved_current is None and stored_release is not None and normalise_version(stored_release) in RELEASE_VERSIONS:
            resolved_current = normalise_version(stored_release)
            current_source = "system_config"

    migrations: tuple[MigrationImpact, ...] = ()
    unclassified: tuple[str, ...] = ()
    classifier_note: str | None = None
    scripts: tuple[MigrationFile, ...] = ()
    migrations_note = ""
    if revision is None:
        try:
            scripts = all_migrations()
            migrations_note = "the database has no recorded revision; these are all migrations this release ships"
        except SchemaTreeError as exc:
            migrations_note = f"the release migration tree could not be read: {exc}"
    else:
        try:
            scripts = migrations_between(revision)
            migrations_note = f"{revision} -> {head or 'head'}"
        except UnknownRevisionError:
            migrations_note = "the database records a revision this release does not ship; no migration from this tree applies (the database is ahead of this release)"
        except SchemaTreeError as exc:
            migrations_note = f"the release migration tree could not be read: {exc}"
    if scripts:
        try:
            migrations = classify_migrations([script.path for script in scripts])
            if revision is not None:
                migrations_note = f"{revision} -> {head or 'head'}"
        except ClassifierUnavailableError as exc:
            unclassified = tuple(script.revision for script in scripts)
            classifier_note = f"the migration classifier is unavailable in this artefact ({exc})"
            migrations_note = f"{len(scripts)} migrations; classification unavailable"

    backup = discover_pre_upgrade_backup(
        _resolve_backup_dir(backup_dir, data_dir),
        fresh_seconds=int(fresh_hours * 3600),
    )

    report = evaluate_preflight(
        target_release=target,
        current_revision=revision,
        current_release=resolved_current,
        current_release_source=current_source if resolved_current is not None else SOURCE_UNRECORDED,
        migrations=migrations,
        migrations_note=migrations_note,
        backup=backup,
        unclassified=unclassified,
        classifier_note=classifier_note,
    )

    if as_json:
        click.echo(json.dumps(_as_dict(report), indent=2, sort_keys=True))
    else:
        click.echo(report.render())
        if revision_note:
            click.echo(f"Note:              {revision_note}")
    ctx.exit(report.exit_code)


def _resolve_backup_dir(backup_dir: Path | None, data_dir: Path | None) -> Path | None:
    import os

    if backup_dir is not None:
        return backup_dir
    env_dir = os.environ.get(_BACKUP_DIR_ENV, "").strip()
    if env_dir:
        return Path(env_dir)
    if data_dir is not None:
        return data_dir
    return None


def _as_dict(report: PreflightReport) -> dict[str, object]:
    """Render a report as a stable JSON object for scripting."""
    return {
        "target_release": report.target_release,
        "current_revision": report.current_revision,
        "current_release": report.current_release,
        "current_release_source": report.current_release_source,
        "window": {
            "inside": report.window.inside,
            "direction": report.window.direction,
            "releases_apart": report.window.releases_apart,
            "detail": report.window.detail,
        },
        "upgrade_stop": {
            "declared": bool(report.target_stops),
            "migrations": [stop.migration for stop in report.target_stops],
            "steps": list(report.answer.steps if report.answer is not None else ()),
        },
        "migrations": [{"revision": migration.revision, "additive": migration.additive, "reason": migration.reason} for migration in report.migrations],
        "unclassified": list(report.unclassified),
        "backup": {
            "path": report.backup.path,
            "age_seconds": report.backup.age_seconds,
            "fresh": report.backup.fresh,
            "detail": report.backup.detail,
        },
        "verdict": report.verdict,
        "verdict_detail": report.verdict_detail,
        "exit_code": report.exit_code,
    }
