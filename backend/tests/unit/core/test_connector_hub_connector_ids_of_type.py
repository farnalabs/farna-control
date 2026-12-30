"""Unit tests for ConnectorHub.connector_ids_of_type (diff_policy lookup)."""

from __future__ import annotations

import uuid
from unittest.mock import MagicMock

from farna.connectors.base import ConnectorType
from farna.core.connector_hub import ConnectorHub


def _connector(connector_type: ConnectorType) -> object:
    connector = MagicMock()
    connector.connector_type = connector_type
    return connector


def test_connector_ids_of_type_empty_before_initialise() -> None:
    hub = ConnectorHub(secrets_backend=MagicMock())
    hub._connectors = {uuid.uuid4(): _connector(ConnectorType.GITHUB)}
    assert not hub.connector_ids_of_type("github")


def test_connector_ids_of_type_returns_matching_ids() -> None:
    hub = ConnectorHub(secrets_backend=MagicMock())
    github_id = uuid.uuid4()
    filesystem_id = uuid.uuid4()
    hub._initialised = True
    hub._connectors = {
        github_id: _connector(ConnectorType.GITHUB),
        filesystem_id: _connector(ConnectorType.FILESYSTEM),
    }
    hub._connector_types = {github_id: "github", filesystem_id: "filesystem"}

    assert hub.connector_ids_of_type("github") == [github_id]
    assert hub.connector_ids_of_type("filesystem") == [filesystem_id]
    assert not hub.connector_ids_of_type("unknown")
    assert not hub.connector_ids_of_type("")


def test_connector_ids_of_type_falls_back_to_connector_enum_type() -> None:
    hub = ConnectorHub(secrets_backend=MagicMock())
    github_id = uuid.uuid4()
    hub._initialised = True
    hub._connectors = {github_id: _connector(ConnectorType.GITHUB)}
    hub._connector_types = {}

    assert hub.connector_ids_of_type("GITHUB") == [github_id]
