"""Reuse the shipped migration-gate core to label migrations.

The upgrade preflight must say, for every migration a release would run, whether
it is additive or non-additive, and why. It does not re-implement that judgement
and it does not depend on repository scripts: it imports
:mod:`farna.migration_gate`, the package the installed release ships, and asks
it. That package is the same single implementation the ``scripts/`` CLI and the
release-stop generator use, so the installed artefact classifies migrations
exactly as CI does.

A raw ``op.execute`` the gate cannot model, with no contraction token and no
non-concurrent ``CREATE INDEX`` on an existing table, is additive and not a stop
(this excludes the annotation-only false-positive class such as role-guarded
``GRANT`` blocks). A raw statement with a contraction token is always recorded;
a non-concurrent index on an existing table is recorded unless the migration's
revision carries a declared acceptance. :func:`farna.migration_gate.classify_stop`
applies that rule, so this preflight and :mod:`farna.schema_release.record`
agree by construction.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from farna.migration_gate import StopImpact


class ClassifierUnavailableError(RuntimeError):
    """The shipped migration-gate core could not be imported (a broken artefact)."""


@dataclass(frozen=True)
class MigrationImpact:
    """One migration's additive/non-additive verdict.

    ``additive`` is ``False`` only for a genuine non-additive change; ``reason``
    then names the kind and the plain-language consequence. An additive
    migration carries an empty ``reason``.
    """

    revision: str
    path: str
    additive: bool
    reason: str


def _classify_stop(path: Path) -> StopImpact | None:
    """Import and call the shipped classifier, mapping an import fault to unavailable."""
    try:
        from farna.migration_gate import classify_stop
    except Exception as exc:  # a broken import is "cannot check", never "additive"
        raise ClassifierUnavailableError(f"the migration-gate core could not be imported: {exc}") from exc
    return classify_stop(path)


def classify_migration(path: Path) -> MigrationImpact:
    """Classify one migration file using the shipped gate core."""
    impact = _classify_stop(path)
    if impact is None:
        return MigrationImpact(revision=path.stem, path=str(path), additive=True, reason="")
    return MigrationImpact(revision=impact.revision or path.stem, path=str(path), additive=False, reason=f"{impact.kind}: {impact.summary}")


def classify_migrations(paths: list[Path]) -> tuple[MigrationImpact, ...]:
    """Classify each migration in *paths*; raises :class:`ClassifierUnavailableError`."""
    return tuple(classify_migration(path) for path in paths)
