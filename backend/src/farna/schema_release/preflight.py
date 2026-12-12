"""Read-only upgrade preflight report (FAR-3138).

This is the pure core of ``farna-control upgrade preflight``: given the database's
recorded revision, this release's version, the migrations that would run, and
what backup exists on disk, it produces a stable report and an exit code. It has
no database, filesystem or Alembic dependency itself - the CLI wires those in - so
it is straightforward to test against the real release-stop record.

The design (FAR-3138): the preflight ships in the TARGET release and is run from
that release against the OLD database, before the new release starts. That is
the only ordering in which the target's migration files are on disk. It is
read-only: it never migrates and never writes.

The skew window comes from ADR 072 and is owned by one number,
``minimum_upgrade_from`` in :mod:`farna.schema_release.record`. This module does
not derive a second window: it asks the record (``check_upgrade``) whether a
direct jump is supported, and it treats "the database is more than one release
ahead of the target" as the one hard skew refusal, because that is the only
direction ADR 072 makes a refusal.

Exit codes (documented in ``docs/upgrade-process.md``):

* ``0`` - the jump is supported (a direct upgrade, or the database is already at
  or one release ahead of the target).
* ``2`` - usage/environment error: no database URL, or the database could not be
  read.
* ``3`` - outside the supported skew window: the database schema is from a
  release more than one newer than the target.
* ``4`` - the jump crosses an upgrade stop and must be installed in order.
* ``5`` - the verdict is unknown (the revision or release is not in the record,
  or the release could not be derived); the command refuses to guess.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from .migration_classifier import MigrationImpact
from .model import ReleaseStop, UpgradeAnswer
from .query import check_upgrade, normalise_version
from .record import RELEASE_STOPS, RELEASE_VERSIONS

EXIT_SUPPORTED = 0
EXIT_USAGE = 2
EXIT_OUTSIDE_WINDOW = 3
EXIT_NEEDS_STEP_THROUGH = 4
EXIT_UNKNOWN = 5

VERDICT_SUPPORTED = "supported"
VERDICT_OUTSIDE_WINDOW = "outside the window"
VERDICT_NEEDS_STEP_THROUGH = "needs step-through"
VERDICT_UNKNOWN = "unknown"

#: Default freshness threshold for a pre-upgrade backup (advisory only).
DEFAULT_FRESH_BACKUP_SECONDS = 24 * 60 * 60

#: Filename prefix of an automatic pre-upgrade snapshot (docs/operations/backup.md).
PRE_UPGRADE_PREFIX = "pre-upgrade-dump-"

#: Source labels for how the current release was determined.
SOURCE_OVERRIDE = "override"
SOURCE_RECORD = "record"
SOURCE_HEAD = "this release's head"
SOURCE_UNRECORDED = "not recorded"


@dataclass(frozen=True)
class WindowStatus:
    """The database/release skew against the one-release window (ADR 072)."""

    inside: bool
    direction: str  # aligned | ahead | behind
    releases_apart: int | None
    detail: str


@dataclass(frozen=True)
class BackupStatus:
    """What could be observed about a pre-upgrade backup on disk."""

    path: str | None
    age_seconds: float | None
    fresh: bool | None
    detail: str


@dataclass(frozen=True)
class PreflightReport:
    """A stable, renderable upgrade preflight report."""

    target_release: str
    current_revision: str | None
    current_release: str | None
    current_release_source: str
    window: WindowStatus
    answer: UpgradeAnswer | None
    target_stops: tuple[ReleaseStop, ...]
    migrations: tuple[MigrationImpact, ...]
    migrations_note: str
    backup: BackupStatus
    verdict: str
    verdict_detail: str
    unclassified: tuple[str, ...] = ()
    classifier_note: str | None = None

    @property
    def exit_code(self) -> int:
        """The exit code for this verdict."""
        return {
            VERDICT_SUPPORTED: EXIT_SUPPORTED,
            VERDICT_OUTSIDE_WINDOW: EXIT_OUTSIDE_WINDOW,
            VERDICT_NEEDS_STEP_THROUGH: EXIT_NEEDS_STEP_THROUGH,
            VERDICT_UNKNOWN: EXIT_UNKNOWN,
        }[self.verdict]

    @property
    def non_additive(self) -> tuple[MigrationImpact, ...]:
        return tuple(migration for migration in self.migrations if not migration.additive)

    def render(self) -> str:
        """Render the report as a stable, human-readable block."""
        lines: list[str] = [
            "Farna Control upgrade preflight (read-only)",
            "",
            f"Target release:    {self.target_release}",
            self._render_schema_line(),
            f"Skew window:       {self._render_window()}",
            self._render_stop_line(),
        ]
        lines.extend(self._render_rolling_lines())
        lines.append(f"Migrations to run: {self._render_migration_count()}")
        lines.extend(self._render_migrations())
        lines.append(f"Pre-upgrade backup: {self.backup.detail}")
        lines.append("  Recovery:        restore from that backup; never downgrade the schema. This command does not verify restorability.")
        lines.append("Next step:         see docs/upgrade-process.md. Helm runs migrations through the single migration step (the migration Job per ADR 072), not each pod's boot; if this chart still migrates in the pod entrypoint, take an out-of-band backup first (the chart takes no snapshot).")
        lines.append("")
        lines.append(f"Verdict:           {self.verdict.upper()} - {self.verdict_detail}")
        return "\n".join(lines)

    def _render_schema_line(self) -> str:
        revision = self.current_revision or "<none recorded>"
        release = f"release not identified ({self.current_release_source})" if self.current_release is None else f"release {self.current_release} ({self.current_release_source})"
        return f"Database schema:   {revision} ({release})"

    def _render_window(self) -> str:
        state = "inside" if self.window.inside else "OUTSIDE"
        return f"{state} the one-release window - {self.window.detail}"

    def _render_stop_line(self) -> str:
        if self.target_stops:
            named = ", ".join(stop.migration for stop in self.target_stops)
            return f"Upgrade stop:      yes - {self.target_release} declares an upgrade stop ({named})"
        return f"Upgrade stop:      no - {self.target_release} declares no upgrade stop"

    def _render_rolling_lines(self) -> list[str]:
        if self.unclassified:
            return [f"Rolling upgrade:   undetermined - {self.classifier_note or 'the migration classifier is unavailable in this artefact'}"]
        if self.verdict == VERDICT_NEEDS_STEP_THROUGH:
            return ["Rolling upgrade:   NOT safe across the release(s) with an upgrade stop; see the step-through order below."]
        if self.non_additive:
            named = ", ".join(migration.revision for migration in self.non_additive)
            return [
                f"Rolling upgrade:   NOT safe across this boundary - the previous release cannot serve the new schema produced by a non-additive migration ({named}).",
                f"Stop-start:        may still be attempted - stop the application, run the migrations, then start {self.target_release}; expect lock contention from a non-concurrent index build or an immediately-valid constraint. This does not mean the direct upgrade fails.",
            ]
        if self.classifier_note is not None:
            return [f"Rolling upgrade:   undetermined - {self.classifier_note}"]
        return ["Rolling upgrade:   safe - every migration this release would run is additive."]

    def _render_migration_count(self) -> str:
        total = len(self.migrations) + len(self.unclassified)
        if total == 0:
            return f"none ({self.migrations_note})" if self.migrations_note else "none"
        additive = len(self.migrations) - len(self.non_additive)
        breakdown = f"{additive} additive, {len(self.non_additive)} non-additive"
        if self.unclassified:
            breakdown += f", {len(self.unclassified)} unclassified"
        return f"{total} ({breakdown}) - {self.migrations_note}"

    def _render_migrations(self) -> list[str]:
        rendered: list[str] = []
        for migration in self.migrations:
            if migration.additive:
                rendered.append(f"  additive      {migration.revision}")
            else:
                rendered.append(f"  non-additive  {migration.revision}: {migration.reason}")
        rendered.extend(f"  unclassified  {revision}" for revision in self.unclassified)
        if self.verdict == VERDICT_NEEDS_STEP_THROUGH and self.answer is not None and self.answer.steps:
            rendered.append(f"  step-through order: {' -> '.join(self.answer.steps)}")
        return rendered


def derive_current_release(revision: str | None, target_release: str, release_head: str | None) -> tuple[str | None, str]:
    """Map the database's recorded revision to the release it corresponds to.

    The record maps every upgrade-stop migration to its released version; a
    revision that is not a stop is only identifiable when it IS this release's
    head. Anything else is "not recorded" and the operator must pass
    ``--current-release`` - the command will not invent a mapping.
    """
    if not revision:
        return None, SOURCE_UNRECORDED
    for stop in RELEASE_STOPS:
        if stop.migration == revision:
            return stop.version, SOURCE_RECORD
    if release_head is not None and revision == release_head:
        return target_release, SOURCE_HEAD
    return None, SOURCE_UNRECORDED


def window_status(current_release: str, target_release: str) -> WindowStatus:
    """The skew between the database's release and the target (ADR 072)."""
    current_index = RELEASE_VERSIONS.index(current_release)
    target_index = RELEASE_VERSIONS.index(target_release)
    apart = target_index - current_index
    if apart == 0:
        return WindowStatus(inside=True, direction="aligned", releases_apart=0, detail="the database is already at this release")
    if apart > 0:
        if apart == 1:
            return WindowStatus(inside=True, direction="behind", releases_apart=1, detail="the database is one release behind (the normal upgrade direction)")
        return WindowStatus(
            inside=True,
            direction="behind",
            releases_apart=apart,
            detail=f"the database is {apart} releases behind; a database behind code is migrated forward, so this is a support boundary, not a refusal",
        )
    ahead = -apart
    if ahead == 1:
        return WindowStatus(inside=True, direction="ahead", releases_apart=1, detail="the database is one release ahead (the rolling-upgrade window)")
    return WindowStatus(
        inside=False,
        direction="ahead",
        releases_apart=ahead,
        detail=f"the database is {ahead} releases ahead; more than one release ahead is the only hard skew refusal",
    )


def discover_pre_upgrade_backup(backup_dir: Path | None, *, now: datetime | None = None, fresh_seconds: int = DEFAULT_FRESH_BACKUP_SECONDS) -> BackupStatus:
    """Report the newest automatic pre-upgrade snapshot in *backup_dir*, honestly.

    Only existence and age are observed. Restorability is never claimed: it is
    proven by a restore's checksum verification, not by the presence of a file.
    """
    moment = now or datetime.now(UTC)
    if backup_dir is None:
        return BackupStatus(None, None, None, "no backup directory was given; pass --backup-dir or --data-dir to locate the snapshot")
    if not backup_dir.is_dir():
        return BackupStatus(None, None, None, f"backup directory {backup_dir} does not exist")
    candidates = sorted(backup_dir.glob(f"{PRE_UPGRADE_PREFIX}*"), key=lambda path: path.stat().st_mtime, reverse=True)
    if not candidates:
        return BackupStatus(None, None, None, f"none found in {backup_dir}")
    newest = candidates[0]
    try:
        modified = datetime.fromtimestamp(newest.stat().st_mtime, tz=UTC)
    except OSError as exc:
        return BackupStatus(str(newest), None, None, f"{newest} exists but its age could not be read ({exc})")
    age_seconds = max(0.0, (moment - modified).total_seconds())
    fresh = age_seconds <= fresh_seconds
    freshness = f"newer than the {fresh_seconds // 3600}h advisory threshold" if fresh else f"older than the {fresh_seconds // 3600}h advisory threshold"
    return BackupStatus(
        path=str(newest),
        age_seconds=age_seconds,
        fresh=fresh,
        detail=f"present at {newest} ({_human_age(age_seconds)} old; {freshness})",
    )


def _human_age(seconds: float) -> str:
    if seconds < 3600:
        return f"{int(seconds // 60)}m"
    if seconds < 86400:
        return f"{seconds / 3600:.1f}h"
    return f"{seconds / 86400:.1f}d"


def evaluate_preflight(
    *,
    target_release: str,
    current_revision: str | None,
    current_release: str | None,
    current_release_source: str,
    migrations: tuple[MigrationImpact, ...],
    migrations_note: str,
    backup: BackupStatus,
    unclassified: tuple[str, ...] = (),
    classifier_note: str | None = None,
) -> PreflightReport:
    """Evaluate the verdict for one upgrade from the real record (pure)."""
    target = normalise_version(target_release)
    current = normalise_version(current_release) if current_release is not None else None
    target_stops = tuple(stop for stop in RELEASE_STOPS if stop.version == target)

    def _report(verdict: str, detail: str, window: WindowStatus, answer: UpgradeAnswer | None) -> PreflightReport:
        return PreflightReport(
            target_release=target,
            current_revision=current_revision,
            current_release=current,
            current_release_source=current_release_source,
            window=window,
            answer=answer,
            target_stops=target_stops,
            migrations=migrations,
            migrations_note=migrations_note,
            backup=backup,
            verdict=verdict,
            verdict_detail=detail,
            unclassified=unclassified,
            classifier_note=classifier_note,
        )

    # Unknown: the record cannot judge this pair. Never guess.
    if target not in RELEASE_VERSIONS:
        detail = f"target release {target} is not covered by the release-stop record (the record covers tagged releases up to {RELEASE_VERSIONS[-1]}); the verdict cannot be given"
        return _report(VERDICT_UNKNOWN, detail, WindowStatus(False, "unknown", None, "the target release is not in the record"), None)
    if current is None:
        detail = "the database's release could not be derived from its schema revision; pass --current-release to identify it"
        return _report(VERDICT_UNKNOWN, detail, WindowStatus(False, "unknown", None, "the database release is unknown"), None)
    if current not in RELEASE_VERSIONS:
        detail = f"current release {current} is not covered by the release-stop record; the verdict cannot be given"
        return _report(VERDICT_UNKNOWN, detail, WindowStatus(False, "unknown", None, "the current release is not in the record"), None)

    window = window_status(current, target)

    # The one hard skew refusal: the database is more than one release ahead.
    if not window.inside:
        detail = f"the database schema is from release {current}, more than one release ahead of target {target}. This target must not serve it: restore the pre-upgrade backup and run the release that owns the database, or install a newer release. Rolling the schema backwards is not supported."
        return _report(VERDICT_OUTSIDE_WINDOW, detail, window, None)

    if current == target:
        return _report(VERDICT_SUPPORTED, f"the database is already at {target}; there is nothing to migrate", window, None)

    if window.direction == "ahead":  # exactly one release ahead
        return _report(
            VERDICT_SUPPORTED,
            f"the database is one release ahead ({current}); {target} serves it inside the one-release window and does not migrate",
            window,
            None,
        )

    answer = check_upgrade(current, target)
    if answer.supported:
        multi_release = window.releases_apart is not None and window.releases_apart > 1
        detail = f"a direct additive upgrade from {current} to {target} is supported (more than one release behind, but no upgrade stop is crossed)" if multi_release else f"a direct upgrade from {current} to {target} is supported"
        return _report(VERDICT_SUPPORTED, detail, window, answer)

    steps = " -> ".join(answer.steps) if answer.steps else "<no ordered path in the record>"
    detail = f"a direct jump from {current} to {target} crosses an upgrade stop; install each release in order: {steps}. A rolling upgrade across the boundary is not safe, and a direct stop-start jump is not supported either."
    return _report(VERDICT_NEEDS_STEP_THROUGH, detail, window, answer)
