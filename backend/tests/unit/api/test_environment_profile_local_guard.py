"""FAR-3279: a `local` environment profile cannot be created/saved without an OS sandbox."""

from __future__ import annotations

import pytest

from farna.api.routes.environment_profiles import _assert_local_profile_config


def test_local_without_sandbox_rejected() -> None:
    with pytest.raises(ValueError, match="must declare an OS sandbox"):
        _assert_local_profile_config("local", {"timeout_seconds": 60}, "outbound")


def test_local_with_mxc_sandbox_accepted() -> None:
    # Does not raise.
    _assert_local_profile_config("local", {"sandbox": {"engine": "mxc"}}, "none")


def test_non_local_provider_is_unaffected() -> None:
    # e2b / docker / kubernetes profiles carry no local-sandbox requirement.
    _assert_local_profile_config("e2b", {}, "outbound")
    _assert_local_profile_config("runner_docker", {}, "outbound")


def test_local_with_selected_allowlist_rejected() -> None:
    with pytest.raises(ValueError, match="cannot enforce"):
        _assert_local_profile_config("local", {"sandbox": {"engine": "mxc"}}, "selected")


def test_local_with_network_none_or_outbound_accepted() -> None:
    _assert_local_profile_config("local", {"sandbox": {"engine": "mxc"}}, "none")
    _assert_local_profile_config("local", {"sandbox": {"engine": "mxc"}}, "outbound")


def test_local_with_sandbox_read_only_or_git_credentials_rejected() -> None:
    with pytest.raises(ValueError, match="cannot enforce"):
        _assert_local_profile_config("local", {"sandbox": {"engine": "mxc", "read_only": True}}, "none")
    with pytest.raises(ValueError, match="cannot enforce"):
        _assert_local_profile_config("local", {"sandbox": {"engine": "mxc", "git_credentials": "scoped"}}, "none")
