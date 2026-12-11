"""Released-version upgrade-stop record (FAR-3154).

The real data lives in :mod:`farna.schema_release.record` (generated from the
published ``bundle-vX.Y.Z`` tags by ``scripts/generate_schema_release_stops.py``)
and the query logic in :mod:`farna.schema_release.query`. Importing this package
has no database dependency.
"""

from __future__ import annotations

from .model import ReleaseStop, UpgradeAnswer
from .query import check_upgrade, normalise_version
from .record import RELEASE_STOPS, RELEASE_VERSIONS

__all__ = [
    "RELEASE_STOPS",
    "RELEASE_VERSIONS",
    "ReleaseStop",
    "UpgradeAnswer",
    "check_upgrade",
    "normalise_version",
]
