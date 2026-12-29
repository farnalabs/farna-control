"""ForgejoConnector — async Forgejo API connector (Gitea-API-compatible)."""

from farna.connectors.base import ConnectorType
from farna.connectors.gitea import GiteaConnector
from farna.connectors.required_check import REQUIRED_CHECK_CONTEXT

__all__ = [
    "DEFAULT_BASE_URL",
    "REQUIRED_CHECK_CONTEXT",
    "ForgejoConnector",
]

DEFAULT_BASE_URL = "https://codeberg.org"


class ForgejoConnector(GiteaConnector):
    """Read/write Forgejo via its Gitea-compatible REST API v1.

    Forgejo exposes the same ``/api/v1`` API as Gitea 1.22, so this connector
    inherits every query and write resource from :class:`GiteaConnector`,
    including ``query("branch_protection")`` and ``write("commit_status")``.
    The default ``base_url`` is ``https://codeberg.org`` (the public Forgejo
    instance); self-hosted instances pass their own root.
    """

    _forge_label = "Forgejo"

    def __init__(self, token: str, base_url: str = DEFAULT_BASE_URL) -> None:
        super().__init__(token, base_url)

    @property
    def connector_type(self) -> ConnectorType:
        return ConnectorType.FORGEJO
