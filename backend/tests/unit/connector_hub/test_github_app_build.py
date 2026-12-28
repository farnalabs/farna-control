from __future__ import annotations

import pytest

from farna.connectors.github import GitHubConnector
from farna.connectors.github.app_auth import GitHubAppCredentials
from farna.core.connector_hub import _build_connector

_PEM = "-----BEGIN PRIVATE KEY-----\nfake-key-for-build-test\n-----END PRIVATE KEY-----"


def test_build_github_with_app_config_uses_short_lived_credentials() -> None:
    connector = _build_connector(
        "github",
        {"github_app_id": "42", "github_installation_id": "77"},
        {"app_private_key": _PEM},
    )

    assert isinstance(connector, GitHubConnector)
    assert connector.credential_class == "short_lived"
    assert isinstance(connector._app, GitHubAppCredentials)
    assert connector._app.app_id == "42"
    assert connector._app.installation_id == "77"
    assert connector._token is None


def test_build_github_with_app_config_keeps_pat_fallback_token() -> None:
    connector = _build_connector(
        "github",
        {"github_app_id": "42", "github_installation_id": "77"},
        {"app_private_key": _PEM, "token": "ghp_fallback"},
    )

    assert isinstance(connector, GitHubConnector)
    assert connector._token == "ghp_fallback"
    assert connector._app is not None
    assert connector.credential_class == "short_lived"


def test_build_github_ghes_base_url_applies_to_app_mode() -> None:
    connector = _build_connector(
        "github",
        {
            "base_url": "https://ghe.example.com/api/v3",
            "github_app_id": "42",
            "github_installation_id": "77",
        },
        {"app_private_key": _PEM},
    )

    assert connector._base_url == "https://ghe.example.com/api/v3"
    assert connector._app is not None


def test_build_github_without_app_config_falls_back_to_pat() -> None:
    connector = _build_connector("github", {}, {"token": "ghp_pat"})

    assert isinstance(connector, GitHubConnector)
    assert connector.credential_class == "static"
    assert connector._token == "ghp_pat"
    assert connector._app is None


def test_build_github_without_token_or_app_raises_missing_credential_key() -> None:
    with pytest.raises(ValueError, match="Missing credential key 'token'"):
        _build_connector("github", {}, {})


def test_build_github_with_non_string_private_key_raises() -> None:
    with pytest.raises(ValueError, match="app_private_key"):
        _build_connector(
            "github",
            {"github_app_id": "42", "github_installation_id": "77"},
            {"app_private_key": 123},
        )


def test_build_github_with_pat_and_base_url_sets_base_url() -> None:
    connector = _build_connector("github", {"base_url": "https://ghe.example.com/api/v3"}, {"token": "ghp_pat"})

    assert connector._base_url == "https://ghe.example.com/api/v3"
    assert connector._app is None


def test_build_github_app_with_base_url_and_non_string_fallback_token() -> None:
    connector = _build_connector(
        "github",
        {
            "base_url": "https://ghe.example.com/api/v3",
            "github_app_id": "42",
            "github_installation_id": "77",
        },
        {"app_private_key": _PEM, "token": 123},
    )

    assert connector._base_url == "https://ghe.example.com/api/v3"
    assert connector._token is None
    assert connector._app is not None


def test_build_github_with_partial_app_config_raises() -> None:
    with pytest.raises(ValueError, match="app_private_key"):
        _build_connector(
            "github",
            {"github_app_id": "42", "github_installation_id": "77"},
            {"token": "ghp_pat"},
        )
    with pytest.raises(ValueError, match="github_installation_id"):
        _build_connector("github", {"github_app_id": "42"}, {"token": "ghp_pat"})
