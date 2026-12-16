"""Release distance between a database's release and an image's release (ADR 072).

This is the **one** definition of schema/release skew distance. The boot guard
(:mod:`farna.db.alignment`), readiness (``farna.api.routes.health``), the upgrade
preflight (:mod:`farna.schema_release.preflight`), the native launcher preflight
(:mod:`farna.launcher.upgrade`) and the signed release manifest's release floor
(:func:`farna.schema_release.query.release_floor`) all read the same generated
released-version record (:mod:`farna.schema_release.record`).

Distance is how many released versions separate the database's release from the
image/target release - never a revision count, because revisions are not
release-aligned (one release adds many migrations, another none; ADR 072
Decision 2). ADR 072 makes distance a reported fact, never a refusal: a release
runs against a database at, behind or ahead of its schema, and only the adjacent
release rollover is supported and rehearsed.

Importing this module touches only the committed record - no database, filesystem
or Alembic dependency.
"""

from __future__ import annotations

from dataclasses import dataclass

from .query import normalise_version
from .record import RELEASE_VERSIONS

__all__ = [
    "DIRECTION_AHEAD",
    "DIRECTION_ALIGNED",
    "DIRECTION_BEHIND",
    "DIRECTION_UNKNOWN",
    "SUPPORTED_ROLLOVER_DISTANCE",
    "SkewStatus",
    "release_distance",
    "skew_status",
]

DIRECTION_ALIGNED = "aligned"
DIRECTION_AHEAD = "ahead"
DIRECTION_BEHIND = "behind"
DIRECTION_UNKNOWN = "unknown"

#: The only distance the support claim covers and rehearses (ADR 072 Decision 4).
SUPPORTED_ROLLOVER_DISTANCE = 1


@dataclass(frozen=True)
class SkewStatus:
    """The direction and release distance between the database and the image.

    ``releases_apart`` is ``None`` when either release is missing or not covered
    by the released-version record, so the distance is genuinely unknown rather
    than guessed. ``direction`` is relative to the database: ``ahead`` means the
    database's release is newer than the image's release.
    """

    direction: str
    releases_apart: int | None
    supported: bool
    detail: str


def _unknown(detail: str) -> SkewStatus:
    return SkewStatus(DIRECTION_UNKNOWN, None, False, detail)


def _numeric_version_key(version: str) -> tuple[int, ...] | None:
    """A comparable integer tuple for a plain ``X.Y.Z`` release, else ``None``.

    Used ONLY to infer the direction when one side is newer than this image's
    released-version record can name - never to count distance (the published
    release sequence has gaps, so version arithmetic would miscount).
    """
    parts = version.split(".")
    for part in parts:
        if not part.isdigit():
            return None
    return tuple(int(part) for part in parts)


def release_distance(database_release: str | None, image_release: str | None) -> SkewStatus:
    """The direction and release distance between a database and an image.

    *database_release* is the database's stamped release identity (ADR 072
    Open 2) or, when the identity is absent, the release derived from
    its recorded revision. *image_release* is this image's release. An unknown
    or uncovered release returns an ``unknown`` status with ``releases_apart``
    ``None`` - never a guessed count.

    When both releases are valid versions but one is newer than the released
    version record this image carries (for example an N-1 image reading a
    database stamped by release N), the direction is inferred from version
    ordering and the distance stays ``None`` rather than being fabricated.
    """
    if not database_release:
        return _unknown("the database has no readable release identity, so the distance in releases is unknown")
    if not image_release:
        return _unknown("this image has no readable release identity, so the distance in releases is unknown")
    current = normalise_version(database_release)
    target = normalise_version(image_release)
    if current == target:
        return SkewStatus(DIRECTION_ALIGNED, 0, True, "the database is at this release")
    current_known = current in RELEASE_VERSIONS
    if not current_known or target not in RELEASE_VERSIONS:
        return _uncovered_release_distance(current, target, current_known)
    return _covered_release_distance(current, target)


def _uncovered_release_distance(current: str, target: str, current_known: bool) -> SkewStatus:
    """Distance when one side is outside this image's released-version record."""
    current_key = _numeric_version_key(current)
    target_key = _numeric_version_key(target)
    if current_key is None or target_key is None or current_key == target_key:
        return _uncovered_unknown(current, target, current_known)
    direction = DIRECTION_BEHIND if target_key > current_key else DIRECTION_AHEAD
    return SkewStatus(
        direction,
        None,
        False,
        f"release distance unknown: {current} / {target} is not fully covered by this image's released-version record; direction {direction} inferred from version ordering",
    )


def _uncovered_unknown(current: str, target: str, current_known: bool) -> SkewStatus:
    """Unknown distance naming whichever side the record does not cover."""
    if not current_known:
        return _unknown(f"database release {current} is not covered by the released-version record, so the distance in releases is unknown")
    return _unknown(f"image release {target} is not covered by the released-version record, so the distance in releases is unknown")


def _covered_release_distance(current: str, target: str) -> SkewStatus:
    """Exact release distance when both releases are in the record."""
    delta = RELEASE_VERSIONS.index(target) - RELEASE_VERSIONS.index(current)
    direction = DIRECTION_BEHIND if delta > 0 else DIRECTION_AHEAD
    distance = abs(delta)
    return SkewStatus(direction, distance, distance <= SUPPORTED_ROLLOVER_DISTANCE, _distance_detail(direction, distance))


def _distance_detail(direction: str, distance: int) -> str:
    """The support-claim detail for an exact release distance."""
    if distance == 1:
        return "the adjacent release - the only distance supported and rehearsed (an upgrade path behind, the rollover ahead)"
    if direction == DIRECTION_AHEAD:
        return "this image boots and serves a database ahead of its schema, skipping the migration it does not own; beyond the adjacent release this is best effort, and an intervening contraction can cause a runtime query error"
    return "the migration chain runs forward; beyond the adjacent release this is best effort, and an intervening contraction can cause a runtime query error"


#: Backwards-compatible name: the preflight historically called this ``skew_status``.
skew_status = release_distance
