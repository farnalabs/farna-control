"""Enumerate the migrations a target release would run.

The upgrade preflight runs from the TARGET release against the OLD database. The
migrations that would run are therefore the ones between the database's recorded
revision and THIS release's head, read from the migration tree this release
ships (``farna.db.health_checks.build_alembic_config`` pins the absolute
``script_location``, so the read works from any working directory).

This module returns the ordered migration files; it does not read or write the
database. Alembic is imported lazily so the CLI still starts when only the
record/window paths are needed.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


class SchemaTreeError(RuntimeError):
    """The release's migration tree could not be read."""


class UnknownRevisionError(SchemaTreeError):
    """The database records a revision this release's migration tree does not ship."""


@dataclass(frozen=True)
class MigrationFile:
    """One Alembic migration file in the release's tree."""

    revision: str
    path: Path


def _script_directory() -> object:
    from alembic.script import ScriptDirectory

    from farna.db.health_checks import build_alembic_config

    try:
        return ScriptDirectory.from_config(build_alembic_config())
    except Exception as exc:  # an unreadable tree is "cannot check"
        raise SchemaTreeError(f"could not read the release migration tree: {exc}") from exc


def release_head() -> str:
    """This release's single migration head revision id."""
    script_dir = _script_directory()
    head = script_dir.get_current_head()  # type: ignore[attr-defined]
    if not head:
        raise SchemaTreeError("the release migration tree has no head revision")
    return str(head)


def release_head_or_none() -> str | None:
    """This release's migration head, or ``None`` when the tree cannot be read."""
    try:
        return release_head()
    except SchemaTreeError:
        return None


def migrations_between(current_revision: str) -> tuple[MigrationFile, ...]:
    """The migrations from *current_revision* (exclusive) up to head, in apply order."""
    script_dir = _script_directory()
    head = script_dir.get_current_head()  # type: ignore[attr-defined]
    if not head:
        raise SchemaTreeError("the release migration tree has no head revision")
    try:
        revisions = list(script_dir.iterate_revisions(head, current_revision))  # type: ignore[attr-defined]
    except Exception as exc:
        raise UnknownRevisionError(f"the database revision {current_revision!r} is not in this release's migration tree: {exc}") from exc
    # iterate_revisions yields newest-first and excludes the lower bound; reverse
    # into the order the migration would apply them.
    return tuple(MigrationFile(revision=script.revision, path=Path(script.path)) for script in reversed(revisions))


def all_migrations() -> tuple[MigrationFile, ...]:
    """Every migration in the tree, in apply order (used for an uninitialised database)."""
    script_dir = _script_directory()
    try:
        revisions = list(script_dir.walk_revisions())  # type: ignore[attr-defined]
    except Exception as exc:
        raise SchemaTreeError(f"could not walk the release migration tree: {exc}") from exc
    return tuple(MigrationFile(revision=script.revision, path=Path(script.path)) for script in reversed(revisions))
