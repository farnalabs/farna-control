"""FAR-3070: one Docker-endpoint resolution for launcher, status probe and hub.

The regression this pins: a fresh native install with a discoverable local
Docker socket and NO ambient ``DOCKER_HOST`` used to read status ``healthy``
while every dispatch failed with
``SandboxDispatchUnboundError: No runtime provider registered for provider_type
'runner_docker'`` — because the status probe resolved the local socket but
``build_hub`` gates the provider on an explicit env endpoint.

The fix: the launcher establishes ``FARNA_CONTROL_DOCKER_HOST`` from a
discovered LOCAL endpoint at boot; the status probe reports exactly whether the
hub would register. These tests exercise that whole chain.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

import pytest

from farna.core.bundled_runner.health_probe import docker_engine_configured
from farna.core.runtime_provider import ProviderNotConfiguredError, build_hub, docker_endpoint
from farna.core.runtime_provider.docker import DockerRuntimeProvider
from farna.core.runtime_provider.docker_endpoint import (
    docker_endpoint_unusable_reason,
    docker_provider_would_register,
    establish_local_docker_endpoint,
    resolve_docker_host,
)

_ENV_VARS = (
    "FARNA_CONTROL_DOCKER_HOST",
    "DOCKER_HOST",
    "DOCKER_CONTEXT",
    "DOCKER_TLS_VERIFY",
    "DOCKER_CERT_PATH",
    "FARNA_CONTROL_DOCKER_ALLOW_INSECURE_ENDPOINT",
    "FARNA_CONTROL_E2B_API_KEY",
    "FARNA_CONTROL_KUBERNETES_ENABLED",
)


def _clear_env(monkeypatch: pytest.MonkeyPatch) -> None:
    # Empty (not deleted): establishment writes FARNA_CONTROL_DOCKER_HOST, and
    # ``monkeypatch.delenv`` on an ABSENT var does not remove a value set later,
    # which would leak into the rest of the session. An empty value reads as
    # unset everywhere (``resolve_docker_host`` uses ``or``).
    for var in _ENV_VARS:
        monkeypatch.setenv(var, "")


def _fake_local_socket(monkeypatch: pytest.MonkeyPatch, socket_path: Path) -> None:
    """Make discovery see exactly one local unix socket at *socket_path*."""
    monkeypatch.setattr(docker_endpoint, "local_docker_socket_paths", lambda home=None: (socket_path,))
    monkeypatch.setattr(docker_endpoint, "_is_unix_socket", lambda path: path == socket_path)
    monkeypatch.setattr(docker_endpoint, "windows_docker_engine_pipe_present", lambda: False)


def _no_local_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(docker_endpoint, "local_docker_socket_paths", lambda home=None: ())
    monkeypatch.setattr(docker_endpoint, "windows_docker_engine_pipe_present", lambda: False)


def _write_context(home: Path, name: str, host: str) -> None:
    """Create a Docker CLI context (config.json + context meta) under *home*."""
    import hashlib
    import json

    docker_dir = home / ".docker"
    docker_dir.mkdir(parents=True, exist_ok=True)
    (docker_dir / "config.json").write_text(json.dumps({"currentContext": name}), encoding="utf-8")
    meta_dir = docker_dir / "contexts" / "meta" / hashlib.sha256(name.encode("utf-8")).hexdigest()
    meta_dir.mkdir(parents=True, exist_ok=True)
    (meta_dir / "meta.json").write_text(json.dumps({"Endpoints": {"docker": {"Host": host}}}), encoding="utf-8")


def _runner_profile() -> Any:
    return SimpleNamespace(provider_type="runner_docker", provider_hint=None)


# ---------------------------------------------------------------------------
# The reported bug: local socket, no ambient DOCKER_HOST
# ---------------------------------------------------------------------------


def test_local_socket_install_registers_provider_and_agrees_with_status(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A discoverable local socket + no ambient DOCKER_HOST must yield a
    registered provider, a resolvable (dispatchable) profile, and a status that
    agrees with the hub. FAILS before the fix: status True, hub unregistered."""
    _clear_env(monkeypatch)
    monkeypatch.setenv("DOCKER_CONTEXT", "default")  # suppress any real config.json
    socket_path = tmp_path / "docker.sock"
    _fake_local_socket(monkeypatch, socket_path)

    establishment = establish_local_docker_endpoint()

    expected = f"unix://{socket_path}"
    assert establishment.changed is True
    assert establishment.source == "socket"
    assert establishment.endpoint == expected
    assert resolve_docker_host() == expected

    hub = build_hub()
    provider = hub.get("runner_docker")
    assert provider is not None, "the hub must register runner_docker for the established endpoint"
    resolved = hub.resolve(_runner_profile())
    assert resolved.provider_id == "runner_docker"

    # Status probe and hub agree — the exact disagreement that caused the bug.
    assert docker_engine_configured() is True
    assert docker_provider_would_register() is True


def test_no_discoverable_socket_reports_unavailable_not_healthy(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """No env, no context, no socket: status is not-configured (never healthy)
    and the hub does not register — they agree on "unavailable"."""
    _clear_env(monkeypatch)
    home = tmp_path / "home"
    home.mkdir()
    _no_local_socket(monkeypatch)

    establishment = establish_local_docker_endpoint(home=home)

    assert establishment.changed is False
    assert establishment.endpoint is None
    assert establishment.source == "none"
    assert resolve_docker_host() is None

    assert docker_engine_configured() is False
    assert docker_provider_would_register() is False
    hub = build_hub()
    assert hub.get("runner_docker") is None
    with pytest.raises(ProviderNotConfiguredError, match="FARNA_CONTROL_DOCKER_HOST"):
        hub.resolve(_runner_profile())


# ---------------------------------------------------------------------------
# Docker contexts: local is established, remote requires explicit config
# ---------------------------------------------------------------------------


def test_local_docker_context_is_established_as_the_env_endpoint(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _clear_env(monkeypatch)
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    home = tmp_path / "home"
    home.mkdir()
    _write_context(home, "desktop-linux", "unix:///Users/someone/.docker/run/docker.sock")

    establishment = establish_local_docker_endpoint(home=home)

    assert establishment.changed is True
    assert establishment.source == "context"
    assert establishment.endpoint == "unix:///Users/someone/.docker/run/docker.sock"
    assert docker_provider_would_register() is True


def test_remote_docker_context_is_not_established_and_reports_remediation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A remote context must NOT be silently converted into FARNA_CONTROL_DOCKER_HOST."""
    _clear_env(monkeypatch)
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    home = tmp_path / "home"
    home.mkdir()
    _write_context(home, "remote", "tcp://remote-engine:2376")

    establishment = establish_local_docker_endpoint(home=home)

    assert establishment.changed is False
    assert establishment.endpoint is None
    assert establishment.source == "unusable"
    assert establishment.unusable_reason is not None
    assert "FARNA_CONTROL_DOCKER_HOST" in establishment.unusable_reason
    assert resolve_docker_host() is None
    assert docker_engine_configured() is False


# ---------------------------------------------------------------------------
# Present-but-unusable endpoint: never healthy, remediation surfaced
# ---------------------------------------------------------------------------


def test_remote_env_endpoint_without_tls_is_unusable_and_surfaces_remediation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_env(monkeypatch)
    monkeypatch.setenv("FARNA_CONTROL_DOCKER_HOST", "tcp://remote-engine:2375")

    reason = docker_endpoint_unusable_reason()
    assert reason is not None
    assert "requires TLS" in reason

    assert docker_engine_configured() is False
    assert docker_provider_would_register() is False
    hub = build_hub()
    assert hub.get("runner_docker") is None
    with pytest.raises(ProviderNotConfiguredError, match="requires TLS"):
        hub.resolve(_runner_profile())


def test_remote_env_endpoint_with_tls_registers_and_reads_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_env(monkeypatch)
    monkeypatch.setenv("FARNA_CONTROL_DOCKER_HOST", "tcp://remote-engine:2376")
    monkeypatch.setenv("DOCKER_TLS_VERIFY", "1")
    monkeypatch.setenv("DOCKER_CERT_PATH", "/certs")

    assert docker_endpoint_unusable_reason() is None
    assert docker_engine_configured() is True
    assert isinstance(build_hub().get("runner_docker"), DockerRuntimeProvider)


def test_docker_provider_module_import_failure_reads_not_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The endpoint gate passing is not enough: an unimportable Docker
    provider module means the hub registers nothing, so status must agree."""
    _clear_env(monkeypatch)
    monkeypatch.setenv("FARNA_CONTROL_DOCKER_HOST", "tcp://127.0.0.1:2375")
    real_import = cast(Any, __import__)

    def _fake_import(name: str, *args: object, **kwargs: object) -> object:
        if name == "farna.core.runtime_provider.docker" or name.startswith("farna.core.runtime_provider.docker."):
            raise ImportError("aiodocker dependency missing")
        return real_import(name, *args, **kwargs)

    with patch("builtins.__import__", side_effect=_fake_import):
        endpoint_passes = docker_provider_would_register()
        engine_configured = docker_engine_configured()
        hub = build_hub()

    assert endpoint_passes is True
    assert engine_configured is False
    assert hub.get("runner_docker") is None


# ---------------------------------------------------------------------------
# Explicit configuration wins; establishment never overrides it
# ---------------------------------------------------------------------------


def test_explicit_env_endpoint_is_never_overwritten_by_discovery(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _clear_env(monkeypatch)
    monkeypatch.setenv("FARNA_CONTROL_DOCKER_HOST", "tcp://localhost:2375")
    socket_path = tmp_path / "docker.sock"
    _fake_local_socket(monkeypatch, socket_path)

    establishment = establish_local_docker_endpoint()

    assert establishment.changed is False
    assert establishment.source == "already-configured"
    assert resolve_docker_host() == "tcp://localhost:2375"


def test_establishment_only_writes_the_canonical_env_var() -> None:
    env = {"DOCKER_HOST": "tcp://localhost:2375"}
    establishment = establish_local_docker_endpoint(env)
    assert establishment.changed is False
    assert env == {"DOCKER_HOST": "tcp://localhost:2375"}


# ---------------------------------------------------------------------------
# Resolution internals: socket paths, context parsing, classification
# ---------------------------------------------------------------------------


def test_local_socket_paths_include_the_supplied_home(tmp_path: Path) -> None:
    paths = docker_endpoint.local_docker_socket_paths(tmp_path)
    assert Path("/run/docker.sock") in paths
    assert tmp_path / ".docker" / "run" / "docker.sock" in paths


def test_local_socket_paths_survive_an_unresolvable_home(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom() -> Path:
        raise RuntimeError("no home")

    monkeypatch.setattr(docker_endpoint.Path, "home", staticmethod(_boom))
    paths = docker_endpoint.local_docker_socket_paths()
    assert paths == (Path("/run/docker.sock"), Path("/var/run/docker.sock"))


def test_is_unix_socket_swallows_oserror(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(self: Path) -> bool:
        raise OSError("stat failed")

    monkeypatch.setattr(docker_endpoint.Path, "is_socket", _boom)
    assert docker_endpoint._is_unix_socket(Path("/whatever")) is False


def test_windows_pipe_present_only_on_win32(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(docker_endpoint.sys, "platform", "linux")
    assert docker_endpoint.windows_docker_engine_pipe_present() is False


def test_windows_pipe_present_when_the_pipe_exists(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(docker_endpoint.sys, "platform", "win32")
    monkeypatch.setattr(docker_endpoint.Path, "exists", lambda self: True)
    assert docker_endpoint.windows_docker_engine_pipe_present() is True


def test_windows_pipe_probe_swallows_oserror(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(self: Path) -> bool:
        raise OSError("pipe stat failed")

    monkeypatch.setattr(docker_endpoint.sys, "platform", "win32")
    monkeypatch.setattr(docker_endpoint.Path, "exists", _boom)
    assert docker_endpoint.windows_docker_engine_pipe_present() is False


def test_docker_socket_endpoint_uses_the_windows_pipe_when_no_unix_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(docker_endpoint, "local_docker_socket_paths", lambda home=None: ())
    monkeypatch.setattr(docker_endpoint, "windows_docker_engine_pipe_present", lambda: True)
    assert docker_endpoint.docker_socket_endpoint() == "npipe:////./pipe/docker_engine"


@pytest.mark.parametrize(
    ("endpoint", "expected"),
    [
        ("unix:///var/run/docker.sock", True),
        ("/var/run/docker.sock", True),
        ("npipe:////./pipe/docker_engine", True),
        ("tcp://localhost:2375", True),
        ("tcp://127.0.0.1:2375", True),
        ("tcp://[::1]:2375", True),
        ("tcp://remote-engine:2375", False),
        ("ssh://user@host", False),
        ("https://remote-engine:2376", False),
        ("tcp://", False),
    ],
    ids=[
        "unix-url",
        "bare-path",
        "named-pipe",
        "loopback-localhost",
        "loopback-ipv4",
        "loopback-ipv6",
        "remote-tcp",
        "ssh",
        "https",
        "tcp-without-host",
    ],
)
def test_auto_establishable_only_accepts_local_endpoints(endpoint: str, expected: bool) -> None:
    assert docker_endpoint._is_auto_establishable_local_endpoint(endpoint) is expected


@pytest.mark.parametrize(
    "config_text",
    ['{"currentContext"', "[1, 2, 3]"],
)
def test_context_resolution_reports_a_malformed_config(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    config_text: str,
) -> None:
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    config = tmp_path / ".docker" / "config.json"
    config.parent.mkdir(parents=True)
    config.write_text(config_text, encoding="utf-8")
    resolved = docker_endpoint.resolve_docker_context_endpoint({}, home=tmp_path)
    assert resolved.error is not None
    assert resolved.host is None


def test_context_resolution_ignores_a_missing_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    resolved = docker_endpoint.resolve_docker_context_endpoint({}, home=tmp_path)
    assert resolved.context_name is None
    assert resolved.host is None


def test_context_resolution_rejects_a_non_string_current_context(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    config = tmp_path / ".docker" / "config.json"
    config.parent.mkdir(parents=True)
    config.write_text('{"currentContext": 5}', encoding="utf-8")
    resolved = docker_endpoint.resolve_docker_context_endpoint({}, home=tmp_path)
    assert resolved.error is not None


def test_context_resolution_reports_missing_metadata(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("DOCKER_CONTEXT", "absent")
    resolved = docker_endpoint.resolve_docker_context_endpoint(home=tmp_path)
    assert resolved.context_name == "absent"
    assert resolved.error is not None


@pytest.mark.parametrize(
    "meta_text",
    ["not-json", "[1, 2, 3]", '{"Endpoints": {}}', '{"Endpoints": {"docker": {}}}'],
)
def test_context_resolution_reports_bad_metadata(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    meta_text: str,
) -> None:
    import hashlib

    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    config = tmp_path / ".docker" / "config.json"
    config.parent.mkdir(parents=True)
    config.write_text('{"currentContext": "desk"}', encoding="utf-8")
    meta = tmp_path / ".docker" / "contexts" / "meta" / hashlib.sha256(b"desk").hexdigest() / "meta.json"
    meta.parent.mkdir(parents=True)
    meta.write_text(meta_text, encoding="utf-8")
    resolved = docker_endpoint.resolve_docker_context_endpoint({}, home=tmp_path)
    assert resolved.error is not None


def test_context_resolution_empty_env_value_means_no_context(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("DOCKER_CONTEXT", "")
    resolved = docker_endpoint.resolve_docker_context_endpoint(home=tmp_path)
    assert resolved.context_name is None
    assert resolved.host is None


def test_context_resolution_survives_an_unresolvable_home(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)

    def _boom() -> Path:
        raise OSError("no home")

    monkeypatch.setattr(docker_endpoint.Path, "home", staticmethod(_boom))
    resolved = docker_endpoint.resolve_docker_context_endpoint({})
    assert resolved.context_name is None
    assert resolved.host is None


def test_discover_reports_a_context_metadata_error(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("DOCKER_CONTEXT", "absent")
    discovery = docker_endpoint.discover_local_docker_endpoint(home=tmp_path)
    assert discovery.endpoint is None
    assert discovery.unusable_reason is not None


def test_discover_prefers_a_local_context_over_the_socket(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    home = tmp_path / "home"
    home.mkdir()
    _write_context(home, "desk", "unix:///custom/docker.sock")
    monkeypatch.setattr(docker_endpoint, "local_docker_socket_paths", lambda home=None: (tmp_path / "system.sock",))
    monkeypatch.setattr(docker_endpoint, "_is_unix_socket", lambda path: True)
    discovery = docker_endpoint.discover_local_docker_endpoint(home=home)
    assert discovery.source == "context"
    assert discovery.endpoint == "unix:///custom/docker.sock"


def test_establishment_reports_none_when_nothing_is_discovered(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _clear_env(monkeypatch)
    monkeypatch.setattr(docker_endpoint, "local_docker_socket_paths", lambda home=None: ())
    monkeypatch.setattr(docker_endpoint, "windows_docker_engine_pipe_present", lambda: False)
    establishment = docker_endpoint.establish_local_docker_endpoint(home=tmp_path)
    assert establishment.source == "none"
    assert establishment.changed is False


def test_establishment_marks_an_already_configured_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)
    monkeypatch.setenv("FARNA_CONTROL_DOCKER_HOST", "unix:///var/run/docker.sock")
    establishment = docker_endpoint.establish_local_docker_endpoint()
    assert establishment.source == "already-configured"
    assert establishment.unusable_reason is None


def test_docker_socket_endpoint_skips_a_non_socket_first(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    first = tmp_path / "not-a-socket"
    first.write_text("x")
    second = tmp_path / "real.sock"
    monkeypatch.setattr(docker_endpoint, "local_docker_socket_paths", lambda home=None: (first, second))
    monkeypatch.setattr(docker_endpoint, "_is_unix_socket", lambda path: path == second)
    assert docker_endpoint.docker_socket_endpoint() == f"unix://{second}"


def test_context_resolution_treats_default_current_context_as_no_context(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    config = tmp_path / ".docker" / "config.json"
    config.parent.mkdir(parents=True)
    config.write_text('{"currentContext": "default"}', encoding="utf-8")
    resolved = docker_endpoint.resolve_docker_context_endpoint({}, home=tmp_path)
    assert resolved.context_name is None
    assert resolved.host is None


def test_context_resolution_with_no_home_returns_the_selected_name(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DOCKER_CONTEXT", "production")

    def _boom() -> Path:
        raise OSError("no home")

    monkeypatch.setattr(docker_endpoint.Path, "home", staticmethod(_boom))
    resolved = docker_endpoint.resolve_docker_context_endpoint()
    assert resolved.context_name == "production"
    assert resolved.host is None
    assert resolved.error is None


def test_discover_treats_a_malformed_context_host_as_unusable(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    _write_context(home, "broken", "tcp://[not-a-host")
    discovery = docker_endpoint.discover_local_docker_endpoint(home=home)
    assert discovery.endpoint is None
    assert discovery.unusable_reason is not None
