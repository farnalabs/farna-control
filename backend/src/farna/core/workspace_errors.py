"""Typed dispatch-refusal errors shared by runner_dispatch and the local provider.

Lives in a dependency-free module so the local runtime provider can raise the
same :class:`WorkspaceFolderRefusedError` the bundled-runner dispatch layer
exposes without importing ``bundled_runner.runner_dispatch`` (which would pull
the pipeline engine into every runtime-provider consumer and break the
package's import-linter contracts). ``runner_dispatch`` re-exports both names,
so every existing importer keeps its exact contract.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

__all__ = [
    "PendingWorkspaceSelection",
    "SandboxDispatchUnboundError",
    "WorkspaceFolderRefusedError",
]


class SandboxDispatchUnboundError(ValueError):
    """Typed config error for a dispatch-unbound pipeline-level provider ref."""


class WorkspaceFolderRefusedError(SandboxDispatchUnboundError):
    """The run's selected host workspace folder is not allowlisted or unusable.

    A :class:`SandboxDispatchUnboundError` subclass so every existing handler of
    the dispatch-unbound family catches it, while the typed ``code`` gives the
    caller an actionable discriminator. Raised BEFORE any provider/workspace is
    created (fail closed).
    """

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        super().__init__(f"{code}: {detail}")


@dataclass(frozen=True)
class PendingWorkspaceSelection:
    """The raw profile selection carried from route resolution to mount time.

    The profile's ``config_json`` is not resolved during route resolution: the
    allowlist is read and validated immediately before workspace creation so a
    folder removed in between is refused. ``resolve`` and ``audit`` are bound
    by the dispatch layer (which owns the database/audit dependencies) so the
    local runtime provider can perform that resolution without importing the
    pipeline/DB packages.
    """

    profile_config: dict[str, Any]
    org_id: str | None
    session_factory: Any | None
    resolve: Callable[..., Awaitable[Any]]
    audit: Callable[..., Awaitable[None]]
