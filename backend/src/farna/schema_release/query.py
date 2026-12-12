"""Query the released-version upgrade-stop record (FAR-3154).

The query answers one question: may an operator upgrade directly from
``current`` to ``target``, and if not, which versions must they install in
order? It reads only the committed record, so it needs no database.
"""

from __future__ import annotations

from .model import ReleaseStop, UpgradeAnswer
from .record import RELEASE_STOPS, RELEASE_VERSIONS

_PREFIXES = ("bundle-v", "v")


def normalise_version(raw: str) -> str:
    """Normalise ``bundle-vX.Y.Z`` / ``vX.Y.Z`` / ``X.Y.Z`` to ``X.Y.Z``."""
    value = raw.strip()
    for prefix in _PREFIXES:
        if value.startswith(prefix):
            return value[len(prefix) :]
    return value


def _stops_in_range(current_index: int, target_index: int) -> tuple[ReleaseStop, ...]:
    return tuple(stop for stop in RELEASE_STOPS if current_index < RELEASE_VERSIONS.index(stop.version) <= target_index)


def _stop_versions(stops: tuple[ReleaseStop, ...]) -> tuple[str, ...]:
    ordered: list[str] = []
    for stop in sorted(stops, key=lambda item: RELEASE_VERSIONS.index(item.version)):
        if stop.version not in ordered:
            ordered.append(stop.version)
    return tuple(ordered)


def _directly_enterable(stops: tuple[ReleaseStop, ...], target: str, current_index: int) -> bool:
    """True when every stop in range targets *target* and is reachable from current."""
    if not stops:
        return True
    return all(stop.version == target and RELEASE_VERSIONS.index(stop.minimum_upgrade_from) <= current_index for stop in stops)


def _step_through(stops: tuple[ReleaseStop, ...], target: str, current_index: int) -> tuple[str, ...]:
    """Build the ordered releases an operator must install, starting after current."""
    steps: list[str] = []
    anchor_index = current_index
    for stop in sorted(stops, key=lambda item: RELEASE_VERSIONS.index(item.version)):
        stop_index = RELEASE_VERSIONS.index(stop.version)
        predecessor = RELEASE_VERSIONS[stop_index - 1]
        if stop_index - 1 > anchor_index and predecessor not in steps:
            steps.append(predecessor)
        if stop.version not in steps:
            steps.append(stop.version)
        anchor_index = stop_index
    if target not in steps:
        steps.append(target)
    return tuple(steps)


def check_upgrade(current: str, target: str) -> UpgradeAnswer:
    """Return whether ``current -> target`` is supported, and the steps if not."""
    current_version = normalise_version(current)
    target_version = normalise_version(target)

    if current_version not in RELEASE_VERSIONS:
        return UpgradeAnswer(
            supported=False,
            current=current_version,
            target=target_version,
            reason=f"unknown current release {current_version!r}; the record covers only tagged bundle-vX.Y.Z releases",
        )
    if target_version not in RELEASE_VERSIONS:
        return UpgradeAnswer(
            supported=False,
            current=current_version,
            target=target_version,
            reason=f"unknown target release {target_version!r}; the record covers only tagged bundle-vX.Y.Z releases",
        )

    current_index = RELEASE_VERSIONS.index(current_version)
    target_index = RELEASE_VERSIONS.index(target_version)
    if target_index <= current_index:
        return UpgradeAnswer(
            supported=False,
            current=current_version,
            target=target_version,
            reason=f"target release {target_version} is not newer than current release {current_version}",
        )

    stops = _stops_in_range(current_index, target_index)
    if _directly_enterable(stops, target_version, current_index):
        reason = f"direct upgrade supported: no release between {current_version} and {target_version} has an upgrade stop" if not stops else f"direct upgrade supported: {target_version} is directly enterable from its predecessor {current_version}"
        return UpgradeAnswer(
            supported=True,
            current=current_version,
            target=target_version,
            reason=reason,
        )

    stop_versions = _stop_versions(stops)
    steps = _step_through(stops, target_version, current_index)
    return UpgradeAnswer(
        supported=False,
        current=current_version,
        target=target_version,
        reason=f"upgrade crosses {len(stop_versions)} released version(s) with an upgrade stop; install each version in order",
        steps=steps,
    )
