"""Database/app release alignment reporter (ADR 072).

ADR 072 (rewritten and accepted 2026-12-12) makes schema/release skew a
reported fact, never a boot refusal.  A release may run against a database at
or behind its own schema (it migrates forward) and against a database ahead of
its schema at any distance (it boots and serves, skipping the migration it does
not own).  A refusal would turn a failed upgrade - or a rollback to the
previous image - into an outage with no working version to fall back to.

So this module **never refuses on skew**:

* the **distance** is how many released versions separate the database's
  stamped release identity (ADR 072 Open 2) from this image's release, computed by
  the ONE shared definition in :func:`farna.schema_release.distance.release_distance`;
* the guard reports the direction (ahead or behind), the distance and the
  recovery guidance, then **proceeds** (returns 0);
* the revision comparison is kept only to answer the migration-ownership
  question for callers that branch on it (``--report`` verdict token: the
  container entrypoints and the Fly release command skip ``alembic upgrade
  heads`` when the database is ahead so they never attempt a revision this
  image does not ship - ADR 072 Decision 3);
* **unreadable state fails open with a log** (ADR 072 Decision 6): a database
  or released-version record that cannot be read at boot is not "ahead"; the
  boot proceeds and the migration runner reports the real fault.

``EXIT_DATABASE_AHEAD`` (78), :class:`DatabaseAheadError` and :func:`format_refusal`
are retained only as compatibility exports: the launcher's service unit and
its entry wrapper still import them, and the compose upgrade harness pins the
exit status and refusal-prefix text.  No code path in this module returns or
raises them any more.
"""

from __future__ import annotations

import logging
import os
import sys
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from farna.schema_release.distance import (
    DIRECTION_AHEAD,
    DIRECTION_ALIGNED,
    DIRECTION_BEHIND,
    SkewStatus,
    release_distance,
)
from farna.schema_release.query import normalise_version

__all__ = [
    "EXIT_DATABASE_AHEAD",
    "EXIT_SCHEMA_PIN_REFUSED",
    "FORWARD_UPGRADE_COMMAND",
    "RECOVERY_COMMAND",
    "STATE_AHEAD",
    "STATE_OK",
    "STATE_PIN_REFUSED",
    "AlignmentCheckError",
    "AlignmentReport",
    "AlignmentResult",
    "DatabaseAheadError",
    "SchemaPinReport",
    "app_version",
    "check_alignment",
    "database_url_from_env",
    "ensure_release_aligned",
    "evaluate_alignment",
    "evaluate_schema_pin",
    "format_refusal",
    "main",
    "read_database_revisions",
    "release_distance",
    "release_head",
    "release_revision_ids",
]

_log = logging.getLogger(__name__)

#: Legacy refusal status (78 = EX_CONFIG).  Kept as a compatibility export: the
#: launcher's systemd unit and entry wrapper import it, and the compose upgrade
#: harness pins it.  The boot guard NEVER returns it on skew (ADR 072 Decision 1).
EXIT_DATABASE_AHEAD = 78

#: Exit status for a boot that refuses to migrate the schema above the durable
#: post-restore schema pin. Distinct from the generic boot-failure status (1)
#: and from the compatibility alignment status, and listed in the systemd
#: unit's RestartPreventExitStatus so a refused boot leaves the service failed
#: rather than restart-looping.
EXIT_SCHEMA_PIN_REFUSED = 77

#: Report-mode verdicts (``python -m farna.db.alignment --report``).  Report mode
#: prints one verdict token on stdout and ALWAYS returns 0.  A caller that OWNS
#: the migration decision branches on the token to skip ``alembic upgrade heads``
#: when the database is ahead of this image (ADR 072 Decision 3).  The default
#: mode reports the distance on stdout and ALSO proceeds (never exit 78).
STATE_AHEAD = "ahead"
STATE_OK = "ok"

#: Verdict token for the mirror-image schema-pin ceiling: this image's own
#: migration head is above the restored schema pin, so migrating would undo the
#: restore. A boot refuses rather than migrating above the pin.
STATE_PIN_REFUSED = "pin_refused"

#: The explicit operator command that clears the post-restore schema pin and
#: migrates forward. The pin is never cleared by a boot.
FORWARD_UPGRADE_COMMAND = "farna-control upgrade forward"

#: The documented recovery command for an invalid schema or corrupt data.
#: Rolling a database backwards is not supported, so the way out is restoring the
#: last pre-upgrade snapshot (FAR-2667) - only after fix-forward fails.
RECOVERY_COMMAND = "farna-control restore <backup-dir> --yes"

#: Driver names the shared migration translator rewrites to a sync driver.
#: PostgreSQL is the only runtime database (ADR 068); anything else is left
#: untouched so a caller-supplied already-sync URL is never rebuilt lossily.
_SYNC_TRANSLATED_DRIVERS = frozenset({"postgres", "postgresql", "postgresql+asyncpg"})


class AlignmentCheckError(RuntimeError):
    """The alignment check could not be performed.

    Callers fail OPEN at boot (ADR 072 Decision 6): a transient database blip
    must not block a legitimate forward upgrade, and the migration runner
    reports the real fault with its own error.
    """


class DatabaseAheadError(RuntimeError):
    """Retained compatibility type; the guard no longer raises on skew (ADR 072)."""


@dataclass(frozen=True)
class AlignmentResult:
    """The database's recorded revisions versus this release's revisions."""

    db_revisions: frozenset[str]
    release_revisions: frozenset[str]

    @property
    def unknown_revisions(self) -> frozenset[str]:
        """Revisions the database records that this release does not know."""
        return self.db_revisions - self.release_revisions

    @property
    def aligned(self) -> bool:
        """True when every recorded database revision is known to this release."""
        return not self.unknown_revisions


@dataclass(frozen=True)
class AlignmentReport:
    """The boot guard's report: revision verdict, release distance and message.

    ``state`` is the migration-ownership verdict (:data:`STATE_AHEAD` when the
    image must skip its migration, else :data:`STATE_OK`).  ``skew`` is the
    release distance from the ONE shared definition.  ``readable`` is False when
    the database or released-version record could not be read (fail-open);
    ``message`` is the loud human report (``None`` when aligned and clean).
    """

    state: str
    alignment: AlignmentResult
    skew: SkewStatus
    database_release: str | None
    database_release_source: str
    image_release: str
    readable: bool
    message: str | None


def app_version() -> str:
    """The running build's version (bundle stamp > package metadata)."""
    from farna.version import get_version

    return get_version()


def database_url_from_env() -> str | None:
    """The migration/admin database URL from the environment, or ``None``.

    ``DATABASE_ADMIN_URL`` (the owner role migrations run as) wins over
    ``DATABASE_URL``.  Unlike ``farna.db.migrations.env`` this reads ONLY the
    process environment: it deliberately has no ``alembic.ini``
    ``sqlalchemy.url`` fallback and does not load ``backend/.env``.  That is
    correct for the guarded startup paths, which always export the URL
    themselves (the container entrypoints, the Fly release command and the
    launcher's composed environment); do not read this as full parity with the
    alembic env.
    """
    for name in ("DATABASE_ADMIN_URL", "DATABASE_URL"):
        value = os.environ.get(name, "").strip()
        if value:
            return value
    return None


def _sync_url(url: str) -> str:
    """Translate a driver URL to a sync SQLAlchemy URL (single translator).

    Only the driver families the migration env knows are rewritten; an
    already-sync URL is returned untouched.  Rebuilding every URL through the
    translator is lossy for schemes it does not map (``urlunparse`` collapses
    ``sqlite:///`` to ``sqlite:/``), which is exactly the kind of silent
    mistranslation this guard must not introduce.
    """
    from sqlalchemy.engine import make_url

    if make_url(url).drivername in _SYNC_TRANSLATED_DRIVERS:
        from farna.db.migrations.env import _to_sync_url

        return _to_sync_url(url)
    return url


def release_revision_ids() -> frozenset[str]:
    """Every revision id the release's migration tree ships.

    Raises :class:`AlignmentCheckError` when the tree cannot be read: an image
    whose own migrations cannot be enumerated cannot claim alignment.
    """
    from farna.db.migration_guard import release_revision_ids as _release_revision_ids

    try:
        return frozenset(_release_revision_ids())
    except Exception as exc:  # any unreadable tree is "cannot check", not "ahead"
        raise AlignmentCheckError(f"could not read the release migration tree: {exc}") from exc


def read_database_revisions(database_url: str) -> frozenset[str]:
    """The revision ids recorded in the database's ``alembic_version`` table.

    An absent table (or an empty one) means a fresh/uninitialised database:
    that is ``frozenset()``, not an error.  Any actual read failure raises
    :class:`AlignmentCheckError` so the caller can fail open.
    """
    from sqlalchemy import create_engine, inspect, text
    from sqlalchemy.engine import Engine
    from sqlalchemy.exc import SQLAlchemyError
    from sqlalchemy.pool import NullPool

    engine: Engine | None = None
    try:
        engine = create_engine(_sync_url(database_url), poolclass=NullPool)
        with engine.connect() as connection:
            if not inspect(connection).has_table("alembic_version"):
                return frozenset()
            rows = connection.execute(text("SELECT version_num FROM alembic_version")).fetchall()
        return frozenset(str(row[0]) for row in rows)
    except (SQLAlchemyError, ValueError) as exc:
        # ``make_url`` (inside ``_sync_url``) raises a bare ``ValueError`` for a
        # malformed URL (e.g. a non-numeric port), outside SQLAlchemy's own
        # hierarchy. Treat it as "cannot check" so ``AlignmentCheckError`` stays
        # the only failure type the callers must handle.
        raise AlignmentCheckError(f"could not read alembic_version: {exc}") from exc
    finally:
        if engine is not None:
            engine.dispose()


def _read_schema_state(database_url: str, image_release: str, image_head: str | None) -> tuple[frozenset[str], str | None, str]:
    """Read revisions + release identity in ONE connection (ADR 072 Open 2).

    The stamped ``schema_release`` identity is authoritative; a database that
    predates the carrier falls back to the update-check echo, then the
    generated revision->release map, and finally the shipped head revision
    (``image_head``, so an as-yet-unreleased head migration still resolves to
    this image's release). Any read failure becomes
    :class:`AlignmentCheckError` so the caller fails open at boot.
    """
    from sqlalchemy import create_engine, inspect, text
    from sqlalchemy.engine import Engine
    from sqlalchemy.exc import SQLAlchemyError
    from sqlalchemy.pool import NullPool

    from farna.schema_release.db_reader import resolve_release_identity

    engine: Engine | None = None
    try:
        engine = create_engine(_sync_url(database_url), poolclass=NullPool)
        with engine.connect() as connection:
            if inspect(connection).has_table("alembic_version"):
                rows = connection.execute(text("SELECT version_num FROM alembic_version")).fetchall()
                revisions = frozenset(str(row[0]) for row in rows)
            else:
                revisions = frozenset()
            release, source = resolve_release_identity(
                connection,
                revisions=revisions,
                image_release=image_release,
                image_head=image_head,
            )
        return revisions, release, source
    except (SQLAlchemyError, ValueError) as exc:
        raise AlignmentCheckError(f"could not read alembic_version: {exc}") from exc
    finally:
        if engine is not None:
            engine.dispose()


def check_alignment(
    db_revisions: Iterable[str],
    release_revisions: Iterable[str],
) -> AlignmentResult:
    """Compare the database's revisions with the release's (pure)."""
    return AlignmentResult(
        db_revisions=frozenset(db_revisions),
        release_revisions=frozenset(release_revisions),
    )


def format_refusal(result: AlignmentResult) -> str:
    """Legacy refusal formatter, retained for importers (the compose harness).

    The guard no longer emits a refusal on skew (ADR 072 Decision 1); new code
    should use :func:`evaluate_alignment` / :func:`release_distance` instead.
    """
    database = ", ".join(sorted(result.unknown_revisions))
    return (
        f"REFUSED: database revision {database} is not known to this release (farna-control {app_version()}); "
        "migrations are forward-only, so this release will not run against a database from a newer release. "
        f"Recover with: {RECOVERY_COMMAND} and then start the release that owns the database, or deploy that release."
    )


def _alignment_direction_phrase(
    skew: SkewStatus,
    ahead: frozenset[str],
    database_release: str | None,
    database_release_source: str,
    image_release: str,
) -> str:
    """The headline naming the skew direction and release distance."""
    distance_phrase = f"by {skew.releases_apart} release(s)" if skew.releases_apart is not None else "(release distance unknown)"
    if skew.direction == DIRECTION_AHEAD:
        return f"DATABASE AHEAD: database release {database_release} is ahead of this image ({image_release}) {distance_phrase}"
    if skew.direction == DIRECTION_BEHIND:
        return f"DATABASE BEHIND: database release {database_release} is behind this image ({image_release}) {distance_phrase}"
    if ahead:
        db_label = database_release or "unrecorded"
        return f"DATABASE AHEAD (release distance unknown): database records revision(s) not shipped by this image ({image_release}); database release {db_label}"
    unknown_label = database_release
    if unknown_label is None:
        unknown_label = "unrecorded" if database_release_source == "unrecorded" else f"unrecorded ({database_release_source})"
    return f"DATABASE RELEASE DISTANCE UNKNOWN: database release {unknown_label}, image release {image_release}"


def _describe_alignment(
    result: AlignmentResult,
    skew: SkewStatus,
    database_release: str | None,
    database_release_source: str,
    image_release: str,
) -> str | None:
    """The loud one-line boot report (None when aligned and clean)."""
    unknown = ", ".join(sorted(result.unknown_revisions))
    ahead = result.db_revisions - result.release_revisions
    if skew.direction == DIRECTION_ALIGNED and not ahead:
        return None
    parts: list[str] = [_alignment_direction_phrase(skew, ahead, database_release, database_release_source, image_release)]
    if unknown:
        parts.append(f"database records revision(s) this image does not ship: {unknown}")
    parts.append(skew.detail)
    if skew.direction == DIRECTION_AHEAD or ahead:
        parts.append(
            f"This image boots and serves the existing schema without migrating (ADR 072 Decision 3). Recovery: deploy the release that owns the database, or restore a pre-upgrade snapshot with `{RECOVERY_COMMAND}` only if the schema is invalid or data is corrupt; never downgrade the schema."
        )
    elif skew.direction == DIRECTION_BEHIND:
        parts.append("This image migrates the schema forward (ADR 072 Decision 1).")
    return "; ".join(parts)


def release_head() -> str | None:
    """This image's shipped migration head revision, or ``None`` when unreadable.

    Used to resolve an unmapped database revision that equals this image's own
    head to this image's release (ADR 072 Open 2), so a new migration number not
    yet in the released-version record does not read as unreadable.
    """
    from farna.schema_release.schema_tree import release_head_or_none

    try:
        return release_head_or_none()
    except Exception:
        return None


def _probe_alignment(database_url: str) -> AlignmentReport:
    """Read the database and build the alignment report; raises on unreadable state."""
    image_release = normalise_version(app_version())
    db_revisions, release, source = _read_schema_state(database_url, image_release, release_head())
    release_revisions = release_revision_ids()
    result = check_alignment(db_revisions, release_revisions)
    skew = release_distance(release, image_release)
    # Skip the migration when the revision set is ahead OR the release distance
    # says ahead: an image which scans ahead only by release identity must still
    # never attempt a migration it does not own (ADR 072 Decision 3).
    ahead = (not result.aligned) or skew.direction == DIRECTION_AHEAD
    state = STATE_AHEAD if ahead else STATE_OK
    message = _describe_alignment(result, skew, release, source, image_release)
    return AlignmentReport(
        state=state,
        alignment=result,
        skew=skew,
        database_release=release,
        database_release_source=source,
        image_release=image_release,
        readable=True,
        message=message,
    )


def evaluate_alignment(database_url: str | None) -> AlignmentReport:
    """The fail-open boot evaluation (ADR 072 Decision 6).

    A missing URL or any unreadable state returns a ``readable=False`` report
    with a loud warning instead of refusing.  A readable database ahead, behind
    or unknown is reported with the shared release distance and ALWAYS proceeds.
    """
    from farna.schema_release.db_reader import SOURCE_UNRECORDED

    image_release = normalise_version(app_version())
    if database_url is None:
        return AlignmentReport(
            state=STATE_OK,
            alignment=AlignmentResult(frozenset(), frozenset()),
            skew=SkewStatus("unknown", None, False, "no database URL"),
            database_release=None,
            database_release_source=SOURCE_UNRECORDED,
            image_release=image_release,
            readable=False,
            message="WARNING: no DATABASE_ADMIN_URL/DATABASE_URL set; skipping the database/app release alignment check",
        )
    try:
        return _probe_alignment(database_url)
    except AlignmentCheckError as exc:
        return AlignmentReport(
            state=STATE_OK,
            alignment=AlignmentResult(frozenset(), frozenset()),
            skew=SkewStatus("unknown", None, False, str(exc)),
            database_release=None,
            database_release_source=SOURCE_UNRECORDED,
            image_release=image_release,
            readable=False,
            message=f"WARNING: database/app release alignment check skipped ({exc})",
        )


@dataclass(frozen=True)
class SchemaPinReport:
    """Whether this release would migrate the schema above the restored pin.

    The mirror of :class:`AlignmentReport`: ``state`` is :data:`STATE_PIN_REFUSED`
    when this release's own migration head is above the pinned restored revision
    and :data:`STATE_OK` when this release cannot migrate above the pin.
    ``message`` is the loud refusal text (``None`` when allowed).
    """

    state: str
    pinned_revision: str
    release_head: str | None
    message: str | None


def evaluate_schema_pin(pinned_revision: str) -> SchemaPinReport:
    """Would this release migrate the database schema ABOVE *pinned_revision*?

    The mirror-image of :func:`evaluate_alignment`: where the alignment report
    compares the database's recorded release/revision with this image (a database
    ahead of the image skips the migration it does not own), this compares this
    image's own migration head with the restored schema pin (an image whose head
    is above the pin must not migrate the restored schema forward). It reuses
    the SAME release migration-tree primitives (:func:`release_revision_ids`,
    :func:`release_head`) and raises :class:`AlignmentCheckError` when the tree
    cannot be read, so the caller fails closed on an unproven ceiling.

    A pin this release does not ship (an older release booted after a newer
    schema was restored) is not above the pin: its own head is behind the
    restored schema and it never migrates past it.
    """
    pinned = pinned_revision.strip() if isinstance(pinned_revision, str) else ""
    if not pinned:
        raise AlignmentCheckError("the schema pin records no restored revision")
    release_revisions = release_revision_ids()
    head = release_head()
    if pinned not in release_revisions:
        return SchemaPinReport(state=STATE_OK, pinned_revision=pinned, release_head=head, message=None)
    if head is None:
        raise AlignmentCheckError(f"could not read this release's migration head to compare against the schema pin {pinned}")
    if head == pinned:
        return SchemaPinReport(state=STATE_OK, pinned_revision=pinned, release_head=head, message=None)
    return SchemaPinReport(
        state=STATE_PIN_REFUSED,
        pinned_revision=pinned,
        release_head=head,
        message=(
            f"SCHEMA PIN REFUSED: state=pinned: the restored schema is pinned at revision {pinned}, and this release's "
            f"migration head {head} would migrate ABOVE the pin (silently undoing the restored schema). This boot "
            f"refuses to migrate above the pin. Clear the pin only with the explicit forward upgrade "
            f"`{FORWARD_UPGRADE_COMMAND}`."
        ),
    )


def ensure_release_aligned(database_url: str) -> AlignmentResult:
    """Report release alignment loudly and return the result; never refuses on skew.

    Raises :class:`AlignmentCheckError` when the check itself cannot run (the
    launcher entry wrapper fails open on that, ADR 072 Decision 6).  A readable
    database ahead of, or behind, this image is logged at WARNING carrying the
    direction, release distance and recovery guidance, and the call proceeds -
    the ADR 072 Decision 1 no-refusal contract.
    """
    report = _probe_alignment(database_url)
    if report.message is not None:
        _log.warning("%s", report.message)
    else:
        _log.debug("database release %s aligned with image release %s", report.database_release, report.image_release)
    return report.alignment


def _evaluate(database_url: str | None) -> tuple[str, str | None]:
    """Return ``(state, reason)`` for a database URL (fail-open wrapper)."""
    report = evaluate_alignment(database_url)
    return report.state, report.message


def main(argv: Sequence[str] | None = None) -> None:
    """Entrypoint for ``python -m farna.db.alignment``.

    ADR 072 Decision 1: the guard never refuses on skew.  Both modes report the
    release distance (direction, distance, recovery guidance) and the process
    always exits 0 (``main`` itself returns ``None``).  An unreadable database
    warns and proceeds (fail-open, Decision 6), letting the migration runner
    report the real fault.

    ``--report`` prints one verdict token (:data:`STATE_AHEAD` or
    :data:`STATE_OK`) on stdout for a caller that owns the migration decision,
    with the loud human report on stderr.  The default mode prints the loud
    human report on stdout (and warnings on stderr).  There is no refusal exit
    status for skew in either mode.

    ``__main__`` calls ``main()`` with no argument, so ``argv`` is ``None`` and
    the real command line (``python -m farna.db.alignment --report``) must be
    read from ``sys.argv``.
    """
    args = list(sys.argv[1:] if argv is None else argv)
    report_mode = "--report" in args
    database_url = database_url_from_env()

    if report_mode:
        if database_url is None:
            sys.stderr.write("WARNING: no DATABASE_ADMIN_URL/DATABASE_URL set; the database/app release alignment check could not run (treating as ok)\n")
        evaluation = evaluate_alignment(database_url)
        if database_url is not None and evaluation.message is not None:
            sys.stderr.write(f"{evaluation.message}\n")
        sys.stdout.write(f"{evaluation.state}\n")
        sys.stdout.flush()
        return

    if database_url is None:
        sys.stderr.write("WARNING: no DATABASE_ADMIN_URL/DATABASE_URL set; skipping the database/app release alignment check\n")
        return
    evaluation = evaluate_alignment(database_url)
    if evaluation.message is None:
        return
    if not evaluation.readable:
        sys.stderr.write(f"{evaluation.message}\n")
    else:
        sys.stdout.write(f"{evaluation.message}\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
    raise SystemExit(0)
