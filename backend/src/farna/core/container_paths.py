"""Shared container-side filesystem paths.

Both the Docker runtime provider and the out-of-process sandbox floor contract
mount a tmpfs at the container ``/tmp`` path. Keeping the path in one leaf
module gives both layers a single definition to import.
"""

from __future__ import annotations

from typing import Final

CONTAINER_TMP: Final[str] = "/tmp"  # noqa: S108 # nosec B108  # NOSONAR - container-side tmpfs mount path (mode=1777 sticky-bit, dropped caps)

__all__ = ["CONTAINER_TMP"]
