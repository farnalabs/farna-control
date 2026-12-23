"""Shared workspace-naming prefix for runtime providers.

Lives in a neutral module so concrete providers (``docker``, ``local``) can
share one definition without importing each other.
"""

from __future__ import annotations

#: Prefix of the container name and host temp directory a workspace lives in.
WORKSPACE_DIR_PREFIX = "modulo-workspace-"
