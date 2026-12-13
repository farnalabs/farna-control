"""Read-only upgrade preflight report.

This is the pure core of ``farna-control upgrade preflight``: given the database's
recorded revision, this release's version, the migrations that would run, and
what backup exists on disk, it produces a stable report and an exit code. It has
no database, filesystem or Alembic dependency itself - the CLI wires those in - so
it is straightforward to test against the real release-stop record.

The design: the preflight ships in the TARGET release and is run from
that release against the OLD database, before the new release starts. That is
the only ordering in which the target's migration files are on disk. It is
read-only: it never migrates and never writes.

ADR 072 (rewritten and accepted 2026-12-12) decides the skew policy this module
follows. It has **direction only and no hard stop**: a release always runs against
a database at or behind its schema, and against one ahead at any distance,
because a boot refusal turns a failed upgrade or a rollback into an outage.
Distance - how many released versions separate the database's release from this
image's release - is reported, never enforced. The support claim stays bounded:
the adjacent-release rollover is the only distance supported and rehearsed;
beyond it is best effort, and an intervening contraction can cause a runtime
query error. ``minimum_upgrade_from`` is a release fact read to describe a jump,
not a boot gate.

So this report informs; it does not block by default. A database beyond the
supported rollover, and a jump that crosses a declared stop, are reported
prominently as unsupported but exit 0. ``--strict`` makes those cases return a
distinct non-zero code for scripted gating. The command only returns non-zero by
default when it genuinely cannot answer: an unreadable or unreachable database,
or an unknown release or revision.

Exit codes (documented in ``docs/upgrade-process.md``):

* ``0`` - answered. A supported direct upgrade, or an unsupported case reported
  as a warning (beyond the supported rollover, or a stop-crossing jump).
* ``2`` - usage/environment error: no database URL, or the database could not be
  read.
* ``3`` - (``--strict`` only) beyond the supported rollover: the database is more
  than one released version ahead of, or behind, the target.
* ``4`` - (``--strict`` only) the jump crosses an upgrade stop and must be
  installed in order.
* ``5`` - the verdict is unknown (the revision or release is not mapped), so the
  distance and the path cannot be given; the command does not guess.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from .migration_classifier import MigrationImpact
from .model import ReleaseStop, UpgradeAnswer
from .query import check_upgrade, normalise_version, release_for_revision
from .record import RELEASE_STOPS, RELEASE_VERSIONS

EXIT_SUPPORTED = 0
EXIT_USAGE = 2
#: Non-zero only under ``--strict``: the database is beyond the supported
#: adjacent-release rollover (a warning by default, per ADR 072).
EXIT_BEYOND_SUPPORTED = 3
#: Non-zero only under ``--strict``: the jump crosses a declared upgrade stop.
EXIT_NEEDS_STEP_THROUGH = 4
#: Always non-zero: the release or revision is not mapped, so the answer is unknown.
EXIT_UNKNOWN = 5

VERDICT_SUPPORTED = "supported"
VERDICT_BEYOND_SUPPORTED = "beyond supported"
VERDICT_NEEDS_STEP_THROUGH = "needs step-through"
VERDICT_UNKNOWN = "unknown"

#: The only distance the support claim covers and rehearses (ADR 072 Decision 4).
SUPPORTED_ROLLOVER_DISTANCE = 1

#: Default freshness threshold for a pre-upgrade backup (advisory only).
DEFAULT_FRESH_BACKUP_SECONDS = 24 * 60 * 60

#: Source labels for how the current release was determined.
SOURCE_OVERRIDE = "override"
SOURCE_RECORD = "record"
SOURCE_HEAD = "this release's head"
SOURCE_DATABASE = "database"
SOURCE_UNRECORDED = "not recorded"


@dataclass(frozen=True)
class SkewStatus:
    """The direction and release distance between the database and the target.

    ``releases_apart`` is ``None`` when neither the database's stamped release
    identity nor its revision maps to a recorded release (ADR 072 Open 2,
    resolved by FAR-3204), so the distance is genuinely unknown rather than
    guessed.
    """

    direction: str  # aligned | ahead | behind | unknown
    releases_apart: int | None
    supported: bool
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
    skew: SkewStatus
    answer: UpgradeAnswer | None
    target_stops: tuple[ReleaseStop, ...]
    migrations: tuple[MigrationImpact, ...]
    migrations_note: str
    backup: BackupStatus
    verdict: str
    verdict_detail: str
    strict: bool = False
    unclassified: tuple[str, ...] = ()
    classifier_note: str | None = None

    @property
    def is_warning(self) -> bool:
        """True when the verdict is unsupported but does not block by default."""
        return self.verdict in {VERDICT_BEYOND_SUPPORTED, VERDICT_NEEDS_STEP_THROUGH}

    @property
    def exit_code(self) -> int:
        """The exit code for this verdict, honouring ``--strict``.

        A warning exits 0 unless ``--strict`` was given; an unknown verdict is
        always non-zero because the command could not answer.
        """
        if self.verdict == VERDICT_UNKNOWN:
            return EXIT_UNKNOWN
        if self.verdict == VERDICT_BEYOND_SUPPORTED:
            return EXIT_BEYOND_SUPPORTED if self.strict else EXIT_SUPPORTED
        if self.verdict == VERDICT_NEEDS_STEP_THROUGH:
            return EXIT_NEEDS_STEP_THROUGH if self.strict else EXIT_SUPPORTED
        return EXIT_SUPPORTED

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
            f"Skew:              {self._render_skew()}",
            self._render_stop_line(),
        ]
        lines.extend(self._render_rolling_lines())
        lines.append(f"Migrations to run: {self._render_migration_count()}")
        lines.extend(self._render_migrations())
        lines.extend(
            [
                f"Pre-upgrade backup: {self.backup.detail}",
                "  Recovery:        restore from that backup; never downgrade the schema. This command does not verify restorability.",
                "Next step:         see docs/upgrade-process.md. Helm runs migrations through the single migration step (the migration Job per ADR 072), not each pod's boot; if this chart still migrates in the pod entrypoint, take an out-of-band backup first (the chart takes no snapshot).",
            ]
        )
        if self.is_warning and not self.strict:
            lines.append("Gating:            advisory - this warning exits 0; pass --strict to return a non-zero exit for scripted gating.")
        lines.append("")
        lines.append(f"Verdict:           {self.verdict.upper()} - {self.verdict_detail}")
        return "\n".join(lines)

    def _render_schema_line(self) -> str:
        revision = self.current_revision or "<none recorded>"
        release = f"release not identified ({self.current_release_source})" if self.current_release is None else f"release {self.current_release} ({self.current_release_source})"
        return f"Database schema:   {revision} ({release})"

    def _render_skew(self) -> str:
        if self.skew.direction == "unknown" or self.skew.releases_apart is None:
            return f"unknown - {self.skew.detail}"
        distance = "distance 0 releases" if self.skew.releases_apart == 0 else f"{self.skew.direction} by {self.skew.releases_apart} release(s)"
        support = "supported (adjacent release)" if self.skew.supported else "beyond the supported adjacent-release rollover (best effort)"
        return f"{distance} - {support}; {self.skew.detail}"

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

    The generated record maps EVERY revision on the tagged chain to the release
    that first shipped it, so a revision that is not an upgrade stop
    still resolves. A revision that is not in the tagged map but IS this
    release's head is an untagged forward migration on this image, so it
    identifies ``target_release``. Anything else - a revision from a release the
    record does not cover, or a deleted/orphaned revision - is "not recorded" and
    the caller must pass ``--current-release``; the command will not invent a
    mapping.
    """
    if not revision:
        return None, SOURCE_UNRECORDED
    release = release_for_revision(revision)
    if release is not None:
        return release, SOURCE_RECORD
    if release_head is not None and revision == release_head:
        return target_release, SOURCE_HEAD
    return None, SOURCE_UNRECORDED


def skew_status(current_release: str, target_release: str) -> SkewStatus:
    """The direction and release distance between the database and the target.

    There is no refusal here: ADR 072 makes distance a reported fact. Only the
    adjacent-release rollover (distance one, either direction) is inside the
    support claim and rehearsed; anything further is best effort.
    """
    current_index = RELEASE_VERSIONS.index(current_release)
    target_index = RELEASE_VERSIONS.index(target_release)
    delta = target_index - current_index
    if delta == 0:
        return SkewStatus("aligned", 0, True, "the database is at this release")
    direction = "behind" if delta > 0 else "ahead"
    distance = abs(delta)
    supported = distance <= SUPPORTED_ROLLOVER_DISTANCE
    if distance == 1:
        detail = "the adjacent release - the only distance supported and rehearsed (an upgrade path behind, the rollover ahead)"
    elif direction == "ahead":
        detail = "this image boots and serves a database ahead of its schema, skipping the migration it does not own; beyond the adjacent release this is best effort, and an intervening contraction can cause a runtime query error"
    else:
        detail = "the migration chain runs forward; beyond the adjacent release this is best effort, and an intervening contraction can cause a runtime query error"
    return SkewStatus(direction, distance, supported, detail)


def _unknown_distance(revision: str | None) -> SkewStatus:
    """The skew when the database's revision cannot be mapped to a release."""
    if revision:
        detail = f"the database revision {revision} is not mapped to a recorded release and the database carries no readable release identity, so the distance in releases is unknown; pass --current-release to identify it"
    else:
        detail = "the database records no schema revision, so the distance in releases is unknown; pass --current-release to identify the release"
    return SkewStatus("unknown", None, False, detail)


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
    # Share the launcher's snapshot prefix so a rename there cannot silently
    # make this glob report "none found".
    from farna.launcher.upgrade import SNAPSHOT_PREFIX

    candidates = sorted(backup_dir.glob(f"{SNAPSHOT_PREFIX}*"), key=lambda path: path.stat().st_mtime, reverse=True)
    if not candidates:
        return BackupStatus(None, None, None, f"none found in {backup_dir}")
    newest = candidates[0]
    modified = datetime.fromtimestamp(newest.stat().st_mtime, tz=UTC)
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
    strict: bool = False,
    unclassified: tuple[str, ...] = (),
    classifier_note: str | None = None,
) -> PreflightReport:
    """Evaluate the verdict for one upgrade from the real record (pure)."""
    target = normalise_version(target_release)
    current = normalise_version(current_release) if current_release is not None else None
    target_stops = tuple(stop for stop in RELEASE_STOPS if stop.version == target)

    def _report(verdict: str, detail: str, skew: SkewStatus, answer: UpgradeAnswer | None) -> PreflightReport:
        return PreflightReport(
            target_release=target,
            current_revision=current_revision,
            current_release=current,
            current_release_source=current_release_source,
            skew=skew,
            answer=answer,
            target_stops=target_stops,
            migrations=migrations,
            migrations_note=migrations_note,
            backup=backup,
            verdict=verdict,
            verdict_detail=detail,
            strict=strict,
            unclassified=unclassified,
            classifier_note=classifier_note,
        )

    # Unknown: the record cannot judge this pair. Never guess.
    if target not in RELEASE_VERSIONS:
        detail = f"target release {target} is not covered by the release-stop record (the record covers tagged releases up to {RELEASE_VERSIONS[-1]}); the distance and path cannot be given"
        return _report(VERDICT_UNKNOWN, detail, SkewStatus("unknown", None, False, "the target release is not in the record"), None)
    if current is None:
        detail = "the database's release could not be derived from its schema revision, so the distance in releases is unknown; pass --current-release to identify it"
        return _report(VERDICT_UNKNOWN, detail, _unknown_distance(current_revision), None)
    if current not in RELEASE_VERSIONS:
        detail = f"current release {current} is not covered by the release-stop record; the distance and path cannot be given"
        return _report(VERDICT_UNKNOWN, detail, SkewStatus("unknown", None, False, "the current release is not in the record"), None)

    skew = skew_status(current, target)

    if current == target:
        return _report(VERDICT_SUPPORTED, f"the database is already at {target}; there is nothing to migrate", skew, None)

    if skew.direction == "ahead":  # the database is ahead: this target serves it and does not migrate
        if skew.supported:
            return _report(
                VERDICT_SUPPORTED,
                f"the database is one release ahead ({current}); {target} serves it without migrating (the adjacent-release rollover, which is supported and rehearsed)",
                skew,
                None,
            )
        return _report(
            VERDICT_BEYOND_SUPPORTED,
            f"the database is {skew.releases_apart} releases ahead of {target}. ADR 072 does not block this - the release boots and serves, skipping the migration it does not own - "
            "but only the adjacent-release rollover is supported and rehearsed; beyond it this is best effort, and an intervening contraction can cause a runtime query error.",
            skew,
            None,
        )

    answer = check_upgrade(current, target)
    if not answer.supported:
        steps = " -> ".join(answer.steps) if answer.steps else "<no ordered path in the record>"
        detail = f"the jump from {current} to {target} crosses an upgrade stop; install each release in order: {steps}. ADR 072 does not block the jump, but the direct path is not the supported one, and a rolling upgrade across the stop is not safe."
        return _report(VERDICT_NEEDS_STEP_THROUGH, detail, skew, answer)

    if skew.supported:
        return _report(VERDICT_SUPPORTED, f"a direct upgrade from {current} to {target} is supported (the adjacent release)", skew, answer)

    return _report(
        VERDICT_BEYOND_SUPPORTED,
        f"the database is {skew.releases_apart} releases behind {target}. ADR 072 does not block this - the migration chain runs forward - but only the adjacent release is supported and rehearsed; beyond it this is best effort, and an intervening contraction can cause a runtime query error.",
        skew,
        answer,
    )
