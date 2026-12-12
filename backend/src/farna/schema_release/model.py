"""Immutable model for the released-version upgrade-stop record (FAR-3154).

The record is data only: importing this module never touches a database, a
settings object or the Alembic environment.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ReleaseStop:
    """One shipped migration that makes its released version a stop.

    ``minimum_upgrade_from`` is the minimum release an operator may upgrade
    *from* directly into ``version``. It is the release's immediate
    predecessor: a release containing a rename (or another contraction) is
    only directly enterable from the release that prepared the expansion.
    """

    version: str
    migration: str
    path: str
    kind: str
    summary: str
    minimum_upgrade_from: str


@dataclass(frozen=True)
class UpgradeAnswer:
    """The answer to one current-to-target version query."""

    supported: bool
    current: str
    target: str
    reason: str
    steps: tuple[str, ...] = ()
